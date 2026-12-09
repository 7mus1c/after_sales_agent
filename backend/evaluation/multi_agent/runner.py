"""单 Agent 与多 Agent 投诉评估 Runner。

用法（在 backend 目录）：

    # 结构验证（不请求真实模型，不需要数据库）
    .venv/bin/python -m evaluation.multi_agent.runner --mode mock --flow both

    # 真实模型评估（需要沙箱租户/订单、数据库、已启动 MCP Server）
    .venv/bin/python -m evaluation.multi_agent.runner \
        --mode real --flow both --allow-real-model \
        --tenant-id <UUID> --user-id <UUID> --order-id <UUID>

指标口径见 README.md；报告默认只输出聚合指标，不写入回答原文。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import statistics
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from app.agents.complaint_triage.prompts import PROMPT_VERSION
from app.agents.ticket_agent.application import run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.agents.ticket_agent.model import create_ticket_agent_model
from app.core.config import settings
from evaluation.multi_agent.dataset import (
    CASES,
    ComplaintCase,
    dataset_metadata,
    render_message,
)
from evaluation.multi_agent.report import render_markdown

# 成本估算：单价可被环境变量覆盖；报告必须注明这是估算而非账单。
DEFAULT_INPUT_PRICE_PER_MILLION = 2.0
DEFAULT_OUTPUT_PRICE_PER_MILLION = 8.0
CURRENCY = "CNY"

MOCK_ANSWER = "[mock] 未调用真实模型，仅验证流程是否完成。"
REPORTS_DIR = Path(__file__).parent / "reports"


class StaticAnswerModel:
    """Mock 模式的最小模型：不请求真实 API，只返回固定回答。"""

    def __init__(self) -> None:
        self.bound_tools: list[Any] = []

    def bind_tools(self, tools):
        self.bound_tools = list(tools)

        async def respond(_prompt_value):
            return AIMessage(content=MOCK_ANSWER)

        return RunnableLambda(func=lambda _value: None, afunc=respond)


@dataclass
class CaseResult:
    case_id: str
    flow: str
    mode: str
    completed: bool
    answer_signal: bool
    latency_ms: int
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost: float = 0.0
    triage_status: str | None = None
    evidence_valid: int = 0
    evidence_rejected: int = 0
    handoff_completeness: float | None = None
    knowledge_citations: int = 0
    debug_artifacts: int = 0
    failure_type: str | None = None


@dataclass
class FlowSummary:
    flow: str
    mode: str
    cases: int
    completed: int
    answer_signal: int
    task_success: int
    latency_mean_ms: float
    latency_p50_ms: float
    input_tokens: int
    output_tokens: int
    total_tokens: int
    estimated_cost: float
    evidence_accuracy: float | None
    handoff_completeness: float | None
    debug_artifacts_mean: float
    failure_rate: float
    failures: list[str] = field(default_factory=list)


def _sum_usage(messages: list[Any]) -> tuple[int, int]:
    input_tokens = 0
    output_tokens = 0
    for message in messages:
        usage = getattr(message, "usage_metadata", None)
        if isinstance(usage, dict):
            input_tokens += int(usage.get("input_tokens") or 0)
            output_tokens += int(usage.get("output_tokens") or 0)
    return input_tokens, output_tokens


def _answer_text(state: dict) -> str:
    for message in reversed(state.get("messages") or []):
        if isinstance(message, AIMessage):
            content = message.content
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(
                    item.get("text", "")
                    for item in content
                    if isinstance(item, dict)
                )
    return ""


def _handoff_completeness(report: dict | None) -> float | None:
    if not report:
        return None
    handoffs = report.get("handoffs") or []
    if not handoffs:
        return 0.0
    required = ("task_id", "agent_name", "status", "conclusion", "source")
    scores: list[float] = []
    for handoff in handoffs:
        present = sum(1 for key in required if handoff.get(key))
        has_evidence = bool(handoff.get("evidence")) or bool(
            handoff.get("status") == "failed" and handoff.get("error")
        )
        scores.append((present + int(has_evidence)) / (len(required) + 1))
    return round(sum(scores) / len(scores), 4)


def _mock_triage_report() -> dict:
    """Mock 研判报告：只用于验证流程与交接字段，不含任何真实证据。"""

    return {
        "status": "partial",
        "conclusion": "[mock] 结构验证报告，未调用真实模型。",
        "plan": [
            {
                "task_id": "mock-policy",
                "agent_name": "policy_subagent",
                "objective": "mock",
            },
            {
                "task_id": "mock-logistics",
                "agent_name": "logistics_subagent",
                "objective": "mock",
            },
        ],
        "handoffs": [
            {
                "task_id": "mock-policy",
                "agent_name": "policy_subagent",
                "status": "partial",
                "conclusion": "[mock] 无真实引用",
                "evidence": [],
                "source": "mock",
                "confidence": None,
                "error": None,
                "unresolved_questions": ["mock 模式不检索知识库"],
            },
            {
                "task_id": "mock-logistics",
                "agent_name": "logistics_subagent",
                "status": "partial",
                "conclusion": "[mock] 无真实物流",
                "evidence": [],
                "source": "mock",
                "confidence": None,
                "error": None,
                "unresolved_questions": ["mock 模式不调用 MCP"],
            },
        ],
        "conflicts": [],
        "evidence_gaps": ["mock"],
        "unresolved_questions": ["mock 模式不代表真实质量"],
        "errors": [],
        "evidence": {
            "valid_count": 0,
            "rejected_count": 0,
            "citation_ids": [],
            "logistics_orders": [],
            "logistics_failures": {},
        },
        "injection_suspected": False,
        "duration_ms": 0,
        "model": None,
        "protocol_version": settings.COMPLAINT_TRIAGE_PROTOCOL_VERSION,
        "prompt_version": PROMPT_VERSION,
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
    }


async def _mock_triage_runner(message, context, model=None):
    return _mock_triage_report()


def _estimate_cost(input_tokens: int, output_tokens: int) -> float:
    input_price = float(
        getattr(
            settings,
            "EVAL_INPUT_PRICE_PER_MILLION",
            DEFAULT_INPUT_PRICE_PER_MILLION,
        )
    )
    output_price = float(
        getattr(
            settings,
            "EVAL_OUTPUT_PRICE_PER_MILLION",
            DEFAULT_OUTPUT_PRICE_PER_MILLION,
        )
    )
    return round(
        input_tokens / 1_000_000 * input_price
        + output_tokens / 1_000_000 * output_price,
        6,
    )


async def _run_case(
    case: ComplaintCase,
    *,
    flow: str,
    mode: str,
    order_id: uuid.UUID,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    db=None,
) -> CaseResult:
    message = render_message(case, str(order_id))
    started = time.perf_counter()

    started_triage = settings.COMPLAINT_TRIAGE_ENABLED
    settings.COMPLAINT_TRIAGE_ENABLED = flow == "multi"
    try:
        if mode == "mock":
            graph = build_ticket_agent_graph(StaticAnswerModel())
            context = TicketAgentContext(tenant_id=tenant_id, user_id=user_id)
            state = await run_ticket_agent(
                graph,
                message,
                context,
                triage_runner=_mock_triage_runner if flow == "multi" else None,
            )
        else:
            model = create_ticket_agent_model()
            graph = build_ticket_agent_graph(model)
            context = TicketAgentContext(
                tenant_id=tenant_id, user_id=user_id, db=db
            )
            state = await run_ticket_agent(
                graph,
                message,
                context,
                triage_model=model if flow == "multi" else None,
            )
    except Exception as exc:  # noqa: BLE001 - 评估记录失败类型，不吞掉结果
        return CaseResult(
            case_id=case.case_id,
            flow=flow,
            mode=mode,
            completed=False,
            answer_signal=False,
            latency_ms=int((time.perf_counter() - started) * 1000),
            failure_type=type(exc).__name__,
        )
    finally:
        settings.COMPLAINT_TRIAGE_ENABLED = started_triage

    answer = _answer_text(state)
    input_tokens, output_tokens = _sum_usage(state.get("messages") or [])
    report = state.get("complaint_triage")
    triage_usage = (report or {}).get("usage") or {}
    input_tokens += int(triage_usage.get("input_tokens") or 0)
    output_tokens += int(triage_usage.get("output_tokens") or 0)

    evidence_valid = 0
    evidence_rejected = 0
    if isinstance(report, dict):
        evidence = report.get("evidence") or {}
        evidence_valid = int(evidence.get("valid_count") or 0)
        evidence_rejected = int(evidence.get("rejected_count") or 0)

    completed = state.get("task_status") == "completed" and bool(answer)
    if flow == "multi" and isinstance(report, dict):
        completed = completed and report.get("status") in {"succeeded", "partial"}

    return CaseResult(
        case_id=case.case_id,
        flow=flow,
        mode=mode,
        completed=completed,
        answer_signal=any(item in answer for item in case.must_mention_any),
        latency_ms=int((time.perf_counter() - started) * 1000),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        estimated_cost=_estimate_cost(input_tokens, output_tokens),
        triage_status=(report or {}).get("status"),
        evidence_valid=evidence_valid,
        evidence_rejected=evidence_rejected,
        handoff_completeness=_handoff_completeness(report),
        knowledge_citations=len(context.knowledge_citations),
        debug_artifacts=len(state.get("messages") or [])
        + len((report or {}).get("handoffs") or []),
    )


def _summarize(results: list[CaseResult], flow: str, mode: str) -> FlowSummary:
    latencies = [item.latency_ms for item in results]
    valid = sum(item.evidence_valid for item in results)
    rejected = sum(item.evidence_rejected for item in results)
    completeness = [
        item.handoff_completeness
        for item in results
        if item.handoff_completeness is not None
    ]
    failures = [
        f"{item.case_id}:{item.failure_type}"
        for item in results
        if not item.completed
    ]
    return FlowSummary(
        flow=flow,
        mode=mode,
        cases=len(results),
        completed=sum(1 for item in results if item.completed),
        answer_signal=sum(1 for item in results if item.answer_signal),
        task_success=sum(
            1 for item in results if item.completed and item.answer_signal
        ),
        latency_mean_ms=round(statistics.mean(latencies), 2) if latencies else 0.0,
        latency_p50_ms=round(statistics.median(latencies), 2) if latencies else 0.0,
        input_tokens=sum(item.input_tokens for item in results),
        output_tokens=sum(item.output_tokens for item in results),
        total_tokens=sum(item.input_tokens + item.output_tokens for item in results),
        estimated_cost=round(sum(item.estimated_cost for item in results), 6),
        evidence_accuracy=(
            round(valid / (valid + rejected), 4) if (valid + rejected) else None
        ),
        handoff_completeness=(
            round(sum(completeness) / len(completeness), 4)
            if completeness
            else None
        ),
        debug_artifacts_mean=(
            round(
                statistics.mean(
                    [item.debug_artifacts for item in results]
                ),
                2,
            )
            if results
            else 0.0
        ),
        failure_rate=round(len(failures) / len(results), 4) if results else 0.0,
        failures=failures,
    )


def _git_commit() -> str | None:
    try:
        return (
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL
            ).strip()
        )
    except (OSError, subprocess.SubprocessError):
        return None


async def run_evaluation(args: argparse.Namespace) -> dict:
    if args.mode == "real":
        if not args.allow_real_model:
            raise SystemExit("真实模型评估必须显式传入 --allow-real-model。")
        missing = [
            name
            for name, value in (
                ("--tenant-id", args.tenant_id),
                ("--user-id", args.user_id),
                ("--order-id", args.order_id),
            )
            if value is None
        ]
        if missing:
            raise SystemExit(
                "真实模型评估需要沙箱数据参数：" + " ".join(missing)
            )

    cases = CASES[: args.limit] if args.limit else CASES
    order_id = args.order_id or uuid.uuid4()
    tenant_id = args.tenant_id or uuid.uuid4()
    user_id = args.user_id or uuid.uuid4()

    results: list[CaseResult] = []
    summaries: list[FlowSummary] = []

    if args.mode == "mock":
        for flow in args.flows:
            flow_results = [
                await _run_case(
                    case,
                    flow=flow,
                    mode=args.mode,
                    order_id=order_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                )
                for case in cases
            ]
            results.extend(flow_results)
            summaries.append(_summarize(flow_results, flow, args.mode))
    else:
        from app.db.session import AsyncSessionLocal

        for flow in args.flows:
            flow_results = []
            for case in cases:
                async with AsyncSessionLocal() as db:
                    flow_results.append(
                        await _run_case(
                            case,
                            flow=flow,
                            mode=args.mode,
                            order_id=order_id,
                            tenant_id=tenant_id,
                            user_id=user_id,
                            db=db,
                        )
                    )
            results.extend(flow_results)
            summaries.append(_summarize(flow_results, flow, args.mode))

    return {
        "run_id": str(uuid.uuid4()),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "mode": args.mode,
        "flows": args.flows,
        "dataset": dataset_metadata(),
        "environment": {
            "python": platform.python_version(),
            "git_commit": _git_commit(),
            "chat_model": settings.DEEPSEEK_MODEL,
            "prompt_version": PROMPT_VERSION,
            "protocol_version": settings.COMPLAINT_TRIAGE_PROTOCOL_VERSION,
            "evaluation_rules_version": "eval-rules-1.0",
            "mcp_url": settings.mcp_logistics_url,
            "langsmith_tracing": settings.LANGSMITH_TRACING,
            "agent_config": {
                "triage_enabled": True,
                "subagents": ["policy_subagent", "logistics_subagent"],
                "supervisor": "complaint_triage_supervisor",
                "max_recursion": 50,
            },
            "tool_config": {
                "policy_tool": "search_after_sales_knowledge",
                "logistics_tool": "get_order_logistics",
                "write_tools_allowed": [],
            },
        },
        "cost_model": {
            "currency": CURRENCY,
            "input_per_million_tokens": DEFAULT_INPUT_PRICE_PER_MILLION,
            "output_per_million_tokens": DEFAULT_OUTPUT_PRICE_PER_MILLION,
            "note": "估算值，不是供应商账单；实际价格以合同为准。",
        },
        "success_rule": (
            "task_success = 流程完成（task_status=completed 且回答非空，"
            "多 Agent 还需研判状态为 succeeded/partial）且回答命中至少一个"
            " must_mention_any 要点；要点命中不等于事实正确性。"
        ),
        "summaries": [asdict(summary) for summary in summaries],
        "cases": [asdict(result) for result in results],
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="单 Agent / 多 Agent 复杂投诉评估（默认 mock）"
    )
    parser.add_argument("--mode", choices=["mock", "real"], default="mock")
    parser.add_argument(
        "--flow",
        choices=["single", "multi", "both"],
        default="both",
        help="single=原单 Agent；multi=Deep Agents 研判",
    )
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--tenant-id", type=uuid.UUID, default=None)
    parser.add_argument("--user-id", type=uuid.UUID, default=None)
    parser.add_argument("--order-id", type=uuid.UUID, default=None)
    parser.add_argument("--allow-real-model", action="store_true")
    parser.add_argument(
        "--write-report",
        action="store_true",
        help="写出 Markdown 报告到 evaluation/multi_agent/REPORT.md",
    )
    parser.add_argument(
        "--json-out",
        action="store_true",
        help="把聚合 JSON 写入 reports/（默认只打印摘要）",
    )
    args = parser.parse_args(argv)
    args.flows = (
        ["single", "multi"] if args.flow == "both" else [args.flow]
    )
    return args


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    report = asyncio.run(run_evaluation(args))
    markdown = render_markdown(report)

    print(markdown)
    if args.write_report:
        (Path(__file__).parent / "REPORT.md").write_text(markdown, encoding="utf-8")
    if args.json_out:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        path = REPORTS_DIR / f"multi_agent_{report['run_id']}.json"
        path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\nJSON 报告：{path}")


if __name__ == "__main__":
    sys.exit(main())
