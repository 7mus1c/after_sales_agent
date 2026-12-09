"""Deep Agents Supervisor 与两个只读 Subagent 的构建与执行。

执行流程：
1. 确定性路由（routing.py）判定为复杂投诉后才会调用本模块；
2. Supervisor 制定调查计划并通过 task 工具委派；
3. policy_subagent 复用 search_after_sales_knowledge 调查政策；
4. logistics_subagent 通过 MCP Client 调查物流；
5. 子 Agent 返回统一 HandoffResult（response_format 强制结构化）；
6. 本模块用可信引用与 MCP 账本二次校验证据；
7. Supervisor 汇总为结构化研判报告，交回原 Agent 流程。

本模块不做任何业务写操作，也不把 Session / MCP 连接写入 State。
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import nullcontext
from typing import Any

import langsmith as ls
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import ValidationError

from app.agents.complaint_triage.prompts import (
    LOGISTICS_SUBAGENT_NAME,
    LOGISTICS_SUBAGENT_PROMPT,
    POLICY_SUBAGENT_NAME,
    POLICY_SUBAGENT_PROMPT,
    PROMPT_VERSION,
    SUPERVISOR_NAME,
    SUPERVISOR_PROMPT,
)
from app.agents.complaint_triage.protocol import (
    ComplaintTriageDraft,
    Evidence,
    HandoffResult,
    TriagePlanItem,
    build_triage_report,
    validate_handoffs,
)
from app.agents.complaint_triage.tracking import TriageStepRecorder
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.tools.knowledge_tools import (
    search_after_sales_knowledge,
)
from app.core.config import settings
from app.mcp.logistics_tool import (
    TriageEvidenceLedger,
    build_logistics_mcp_tool,
)

logger = logging.getLogger(__name__)

# 研判子图递归上限：Supervisor + 2 个子 Agent + 结构化输出，留出余量。
TRIAGE_RECURSION_LIMIT = 50


def _model_name(model: Any) -> str | None:
    for attribute in ("model_name", "model"):
        value = getattr(model, attribute, None)
        if isinstance(value, str) and value:
            return value
    return None


def build_subagent_specs(
    context: TicketAgentContext,
    ledger: TriageEvidenceLedger,
    *,
    policy_model: BaseChatModel | None = None,
    logistics_model: BaseChatModel | None = None,
) -> list[dict]:
    """构建两个只读 Subagent 的声明。

    - tools 只包含显式允许的只读工具；
    - response_format 强制结构化交接；
    - 不包含任何退款、换货、投诉升级等写工具。
    """

    policy: dict = {
        "name": POLICY_SUBAGENT_NAME,
        "description": (
            "独立调查企业售后政策，返回结构化政策结论与真实 citation 证据。"
        ),
        "system_prompt": POLICY_SUBAGENT_PROMPT,
        "tools": [search_after_sales_knowledge],
        # 显式使用 Tool Strategy：DeepSeek 等模型对原生 JSON Schema 输出支持
        # 不稳定，工具调用是更可靠的结构化通道。
        "response_format": ToolStrategy(HandoffResult),
    }
    if policy_model is not None:
        policy["model"] = policy_model

    logistics: dict = {
        "name": LOGISTICS_SUBAGENT_NAME,
        "description": (
            "通过独立 MCP 物流服务查询订单物流，返回结构化物流结论与来源。"
        ),
        "system_prompt": LOGISTICS_SUBAGENT_PROMPT,
        "tools": [build_logistics_mcp_tool(context, ledger)],
        "response_format": ToolStrategy(HandoffResult),
    }
    if logistics_model is not None:
        logistics["model"] = logistics_model

    return [policy, logistics]


def build_complaint_triage_agent(
    *,
    model: BaseChatModel,
    context: TicketAgentContext,
    ledger: TriageEvidenceLedger,
    policy_model: BaseChatModel | None = None,
    logistics_model: BaseChatModel | None = None,
):
    """使用 Deep Agents 构建复杂投诉研判 Supervisor。"""

    from deepagents import create_deep_agent

    return create_deep_agent(
        model=model,
        # Supervisor 不直接持有任何业务写工具；task 由 Deep Agents 注入。
        tools=[],
        system_prompt=SUPERVISOR_PROMPT,
        subagents=build_subagent_specs(
            context,
            ledger,
            policy_model=policy_model,
            logistics_model=logistics_model,
        ),
        response_format=ToolStrategy(ComplaintTriageDraft),
        context_schema=TicketAgentContext,
        name=SUPERVISOR_NAME,
    )


def _content_text(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts) if parts else None
    return None


def _sum_usage(messages: list[Any]) -> dict:
    """汇总模型返回的 usage_metadata；缺失时保持 0，不做估算。"""

    input_tokens = 0
    output_tokens = 0
    total_tokens = 0
    for message in messages:
        usage = getattr(message, "usage_metadata", None)
        if not isinstance(usage, dict):
            continue
        input_tokens += int(usage.get("input_tokens") or 0)
        output_tokens += int(usage.get("output_tokens") or 0)
        total_tokens += int(usage.get("total_tokens") or 0)
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
    }


def _extract_handoffs(
    messages: list[Any],
) -> tuple[list[HandoffResult], list[str]]:
    """从 task 工具的 ToolMessage 中解析结构化交接结果。"""

    task_call_ids: set[str] = set()
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        for call in message.tool_calls or []:
            if call.get("name") == "task" and call.get("id"):
                task_call_ids.add(str(call["id"]))

    handoffs: list[HandoffResult] = []
    errors: list[str] = []
    for message in messages:
        if not isinstance(message, ToolMessage):
            continue
        if str(message.tool_call_id) not in task_call_ids:
            continue
        text = _content_text(message.content)
        if not text:
            errors.append("task_output_empty")
            continue
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            # 子 Agent 未按结构返回（或 task 工具返回错误文本）。
            errors.append("task_output_not_json")
            continue
        if not isinstance(data, dict):
            errors.append("task_output_invalid")
            continue
        try:
            handoffs.append(HandoffResult.model_validate(data))
        except ValidationError:
            errors.append("task_output_schema_invalid")
    return handoffs, errors


def _draft_from_result(result: dict) -> tuple[ComplaintTriageDraft | None, list[str]]:
    raw = result.get("structured_response")
    if raw is None:
        return None, ["supervisor_structured_response_missing"]
    if isinstance(raw, ComplaintTriageDraft):
        return raw, []
    if isinstance(raw, dict):
        try:
            return ComplaintTriageDraft.model_validate(raw), []
        except ValidationError:
            return None, ["supervisor_structured_response_invalid"]
    return None, ["supervisor_structured_response_invalid"]


def _fallback_draft(validation) -> ComplaintTriageDraft:
    """Supervisor 未返回结构化结论时的确定性兜底。

    仍以已校验的子 Agent 结果为准：保留成功/部分成功结论与未解决问题，
    只把「主管没有给出结构化汇总」记录为错误，不把整次研判判为失败。
    """

    handoffs = validation.handoffs
    usable = [item for item in handoffs if item["status"] != "failed"]
    status = "partial" if usable else "failed"
    conclusions = [
        f"[{item['agent_name']}] {item['conclusion']}"
        for item in handoffs
        if item["conclusion"]
    ]
    conclusion = "；".join(conclusions)[:2000] or "研判未生成结论，请人工复核。"
    unresolved: list[str] = []
    for item in handoffs:
        unresolved.extend(item.get("unresolved_questions") or [])
    return ComplaintTriageDraft(
        status=status,
        conclusion=conclusion,
        plan=[
            TriagePlanItem(
                task_id=item["task_id"],
                agent_name=item["agent_name"],
                objective="subagent_handoff",
            )
            for item in handoffs
        ],
        conflicts=[],
        unresolved_questions=unresolved[:10],
        evidence_gaps=validation.violations[:5],
        confidence=None,
    )


def _trace_metadata(
    context: TicketAgentContext, model: BaseChatModel
) -> dict[str, Any]:
    """业务 Run ID / Attempt 与组件信息，写入 LangSmith Trace Metadata。"""

    metadata: dict[str, Any] = {
        "agent_component": "complaint_triage",
        "agent_name": SUPERVISOR_NAME,
        "architecture": "multi_agent",
        "protocol_version": settings.COMPLAINT_TRIAGE_PROTOCOL_VERSION,
        "triage_protocol_version": settings.COMPLAINT_TRIAGE_PROTOCOL_VERSION,
        "prompt_version": PROMPT_VERSION,
    }
    if context.run_id is not None:
        metadata["agent_run_id"] = str(context.run_id)
    if context.attempt is not None:
        metadata["agent_attempt"] = context.attempt
    model_name = _model_name(model)
    if model_name:
        metadata["model"] = model_name
    return metadata


def _failure_report(
    *,
    error_code: str,
    duration_ms: int,
    model_name: str | None,
    ledger: TriageEvidenceLedger,
    trusted_citations: dict[str, dict],
) -> dict:
    """整条研判链失败的兜底结果：明确失败，不伪造任何证据。"""

    validation = validate_handoffs(
        [], trusted_citations=trusted_citations, ledger=ledger
    )
    return build_triage_report(
        draft=None,
        validation=validation,
        trusted_citations=trusted_citations,
        ledger=ledger,
        duration_ms=duration_ms,
        model_name=model_name,
        protocol_version=settings.COMPLAINT_TRIAGE_PROTOCOL_VERSION,
        prompt_version=PROMPT_VERSION,
        build_errors=[error_code],
    )


async def run_complaint_triage(
    message: str,
    context: TicketAgentContext,
    *,
    model: BaseChatModel | None = None,
    policy_model: BaseChatModel | None = None,
    logistics_model: BaseChatModel | None = None,
    agent=None,
    extra_callbacks: list | None = None,
) -> dict:
    """执行一次复杂投诉研判，返回 JSON 可序列化的结构化报告。

    任何子 Agent 或 Supervisor 的失败都不会无条件抛出：
    调用方（原 Agent 流程）始终能拿到一份明确标注 failed/partial 的报告。
    """

    started = time.perf_counter()
    ledger = TriageEvidenceLedger()

    if not settings.COMPLAINT_TRIAGE_ENABLED:
        return _failure_report(
            error_code="complaint_triage_disabled",
            duration_ms=0,
            model_name=_model_name(model) if model is not None else None,
            ledger=ledger,
            trusted_citations={},
        )

    if model is None and agent is None:
        from app.agents.ticket_agent.model import create_ticket_agent_model

        model = create_ticket_agent_model()

    try:
        triage_agent = agent or build_complaint_triage_agent(
            model=model,
            context=context,
            ledger=ledger,
            policy_model=policy_model,
            logistics_model=logistics_model,
        )
    except Exception:  # noqa: BLE001 - 构建失败不得导致整个 Run 失败
        logger.exception("构建复杂投诉研判 Supervisor 失败")
        return _failure_report(
            error_code="complaint_triage_build_failed",
            duration_ms=int((time.perf_counter() - started) * 1000),
            model_name=_model_name(model) if model is not None else None,
            ledger=ledger,
            trusted_citations={},
        )

    recorder = TriageStepRecorder(context)
    config: dict[str, Any] = {
        "recursion_limit": TRIAGE_RECURSION_LIMIT,
        "callbacks": [recorder, *(extra_callbacks or [])],
        "metadata": _trace_metadata(context, model) if model is not None else {},
    }

    try:
        result = await triage_agent.ainvoke(
            {"messages": [HumanMessage(content=message)]},
            context=context,
            config=config,
        )
    except Exception:  # noqa: BLE001 - 子 Agent/Supervisor 失败不等同于 Run 失败
        logger.exception("复杂投诉研判执行失败")
        return _failure_report(
            error_code="complaint_triage_failed",
            duration_ms=int((time.perf_counter() - started) * 1000),
            model_name=_model_name(model) if model is not None else None,
            ledger=ledger,
            trusted_citations=dict(context.knowledge_citations),
        )

    messages = result.get("messages") or []
    raw_handoffs, parse_errors = _extract_handoffs(messages)
    draft, draft_errors = _draft_from_result(result)
    trusted_citations = dict(context.knowledge_citations)

    # 汇总节点只在已有父 Run 时创建：直接调用研判（例如离线评测）时保持
    # 单一根 Trace，不额外制造第二个根节点。
    aggregation_metadata: dict[str, Any] = (
        _trace_metadata(context, model)
        if model is not None
        else {
            "protocol_version": settings.COMPLAINT_TRIAGE_PROTOCOL_VERSION,
            "prompt_version": PROMPT_VERSION,
        }
    )
    aggregation_metadata.update(
        {
            "agent_component": "complaint_triage",
            "agent_name": "complaint_triage_aggregation",
            "architecture": "multi_agent",
        }
    )
    aggregation_trace = (
        ls.trace(
            "complaint_triage_aggregation",
            "chain",
            inputs={
                "handoff_count": len(raw_handoffs),
                "draft_present": draft is not None,
            },
            metadata=aggregation_metadata,
        )
        if ls.get_current_run_tree() is not None
        else nullcontext()
    )
    async with aggregation_trace as aggregation_run:
        validation = validate_handoffs(
            raw_handoffs,
            trusted_citations=trusted_citations,
            ledger=ledger,
        )
        if draft is None:
            # 模型未返回结构化结论时，用已校验交接确定性汇总；
            # draft_errors 仍保留在报告中，便于排障，但不把有效证据判为失败。
            draft = _fallback_draft(validation)
        report = build_triage_report(
            draft=draft,
            validation=validation,
            trusted_citations=trusted_citations,
            ledger=ledger,
            duration_ms=int((time.perf_counter() - started) * 1000),
            model_name=_model_name(model) if model is not None else None,
            protocol_version=settings.COMPLAINT_TRIAGE_PROTOCOL_VERSION,
            prompt_version=PROMPT_VERSION,
            build_errors=[*parse_errors, *draft_errors],
            usage=_sum_usage(messages),
        )
        if aggregation_run is not None:
            # task_id 属于子任务级元数据：按交接逐个记录，方便从 Trace 直接定位。
            aggregation_run.add_metadata(
                {
                    "task_ids": [item["task_id"] for item in validation.handoffs],
                    "handoffs": [
                        {
                            "task_id": item["task_id"],
                            "agent_name": item["agent_name"],
                            "status": item["status"],
                        }
                        for item in validation.handoffs
                    ],
                }
            )
            aggregation_run.end(
                outputs={
                    "status": report["status"],
                    "handoff_count": len(validation.handoffs),
                    "evidence_valid": report["evidence"]["valid_count"],
                    "evidence_rejected": report["evidence"]["rejected_count"],
                }
            )
        return report


__all__ = [
    "Evidence",
    "TRIAGE_RECURSION_LIMIT",
    "build_complaint_triage_agent",
    "build_subagent_specs",
    "run_complaint_triage",
]
