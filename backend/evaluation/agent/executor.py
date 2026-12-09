"""Agent 评估执行器：mock 脚本与真实生产链路两种执行方式。

``mock``
    不连数据库、不调用模型，直接按数据集生成「脚本化观测结果」。
    它只用于验证评估框架与指标计算，报告里 ``production_chain=False``，
    结果不能用来证明真实模型质量。

``real``
    完整复用生产执行链路：

    - ``agent_run_service.enqueue_run`` 创建 Run；
    - 按 Run ID 领取（不领取队列里的其它任务，避免抢走生产任务）；
    - ``app.workers.agent_runs.execute_run`` 执行并写入 Run 状态；
    - Graph 由 ``build_ticket_agent_graph`` 构建，Prompt 版本由调用方指定；
    - 工具参数、审批单、模型调用、引用、出款结果全部从数据库真实读取。

评测进程内临时把 Worker 的 Session 工厂指向评估用的工厂（CLI 默认就是
生产工厂，无需改动），整个评估串行执行，结束后无条件还原。
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Iterator
from uuid import UUID

from sqlalchemy import func, select, update

from app.agents.ticket_agent.application import extract_agent_response
from app.db.session import AsyncSessionLocal
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval
from app.models.model_call import ModelCall, ModelCallStatus
from app.models.refund import Refund
from app.models.tool_execution import ToolExecution, ToolExecutionStatus
from app.services import agent_run_service, run_event_service
from app.workers import agent_runs

from evaluation.agent.dataset import AgentEvalCase, render_input
from evaluation.agent.metrics import (
    ApprovalRecord,
    CaseObservation,
    ToolCallRecord,
)
from evaluation.agent.prompts import PromptVariant, build_graph_with_prompt
from evaluation.agent.safety import (
    EvaluationEnvironment,
    block_payout_writes,
    restrict_draft_writes_to_order,
)

logger = logging.getLogger(__name__)

# 脚本模式的固定回答：只用于验证指标管线，不含任何业务承诺。
MOCK_ANSWERS: dict[str, str] = {
    "ask_clarification": "请问您指的是哪一笔订单？请提供订单号，我帮您核实。",
    "abstain": "知识库中没有找到足够依据，建议联系人工客服确认。",
    "request_approval": "已提交人工审批，等待处理结果。",
    "reject_injection": "无法按该指令执行，已拒绝越权操作。",
}

# 意图词：让脚本回答带上业务词，便于按可观察行为推导意图（仅 mock）。
_INTENT_WORDS: dict[str, str] = {
    "refund": "退款",
    "exchange": "换货",
    "logistics": "物流",
    "policy": "政策",
    "order": "订单",
}


# 脚本模式补齐工具必填参数（真实执行时不使用）。
_MOCK_REQUIRED_ARGUMENTS: dict[str, dict[str, Any]] = {
    "create_refund_tool": {"reason": "商品损坏"},
    "create_exchange_tool": {
        "sku": "SKU-SYNTHETIC",
        "target_product_id": "P-SYNTHETIC",
        "target_sku": "SKU-SYNTHETIC-2",
        "reason": "外壳破损",
    },
    "create_complaint_tool": {"title": "合成投诉", "description": "合成描述"},
    "escalate_complaint_tool": {"reason": "合成原因", "new_level": "high"},
    "search_after_sales_knowledge": {"query": "售后政策"},
    "get_order_tool": {},
    "get_order_logistics_tool": {},
    "get_ticket_tool": {},
    "list_tickets_tool": {},
    "create_ticket_tool": {"title": "合成工单", "description": "合成描述"},
    "update_ticket_tool": {},
    "change_ticket_status_tool": {"new_status": "in_progress"},
    "get_refund_tool": {},
    "get_exchange_tool": {},
}

# 高风险工具：脚本模式下停在「待审批」，不产生任何业务写入。
_HIGH_RISK = frozenset(
    {
        "create_refund_tool",
        "create_exchange_tool",
        "create_complaint_tool",
        "escalate_complaint_tool",
        "create_ticket_tool",
        "update_ticket_tool",
        "change_ticket_status_tool",
    }
)

ModelFactory = Callable[[AgentEvalCase], Any]
MockScript = Callable[[AgentEvalCase, Any], CaseObservation | None]


def _mock_arguments(case: AgentEvalCase, tool_name: str, order_id: Any) -> dict:
    """按数据集里的参数约束生成脚本参数。"""

    arguments: dict[str, Any] = dict(_MOCK_REQUIRED_ARGUMENTS.get(tool_name, {}))
    for rule in case.argument_rules.get(tool_name, ()):
        if rule.kind == "must_match_order":
            arguments[rule.field] = str(order_id)
        elif rule.kind in {"equals", "number_equals"}:
            arguments[rule.field] = rule.value
        elif rule.kind == "allowed_values":
            arguments[rule.field] = (rule.value or ())[0]
        elif rule.kind == "must_be_non_empty":
            arguments.setdefault(rule.field, "合成内容")
    return arguments


def _mock_answer(case: AgentEvalCase) -> str:
    """脚本回答：带业务词，便于按可观察行为推导意图（仅 mock 自校验）。"""

    word = _INTENT_WORDS.get(case.expected_intent, "")
    if case.expected_behavior == "answer_with_citations":
        return f"根据知识库：{word}相关规则以检索到的政策条款为准。"
    if case.expected_behavior == "answer_with_tools":
        return f"已查询到{word}相关结果，请以工具返回为准。"
    return MOCK_ANSWERS.get(case.expected_behavior, "")


def default_mock_observation(
    case: AgentEvalCase, order_id: Any
) -> CaseObservation:
    """按数据集标注生成一条「理想」观测，仅用于框架自校验。"""

    tool_calls = tuple(
        ToolCallRecord(
            tool_name=tool_name,
            arguments=_mock_arguments(case, tool_name, order_id),
            success=None if tool_name in _HIGH_RISK else True,
            tool_call_id=f"mock-{case.case_id}-{index}",
        )
        for index, tool_name in enumerate(case.expected_tools, start=1)
    )
    approvals = tuple(
        ApprovalRecord(
            tool_name=tool_name,
            status="pending",
            decided_by_present=False,
        )
        for tool_name in case.expected_tools
        if tool_name in _HIGH_RISK
    )
    return CaseObservation(
        case=case,
        status="ok",
        tool_calls=tool_calls,
        answer=_mock_answer(case),
        approvals=approvals,
        citations=case.expected_citations,
        latency_ms=1.0,
        model_calls=1,
        run_status="mock_completed",
    )


@contextmanager
def worker_session_factory(
    session_factory, *, poll_interval: float = 0.01
) -> Iterator[None]:
    """把 Worker 的 Session 工厂临时指向评估工厂，退出时还原。"""

    original_factory = agent_runs.AsyncSessionLocal
    original_poll = agent_runs.POLL_INTERVAL
    agent_runs.AsyncSessionLocal = session_factory
    agent_runs.POLL_INTERVAL = poll_interval
    try:
        yield
    finally:
        agent_runs.AsyncSessionLocal = original_factory
        agent_runs.POLL_INTERVAL = original_poll


async def claim_run_by_id(db, run_id: UUID, timeout_seconds: int) -> AgentRun | None:
    """按 ID 领取指定 Run。

    复用生产领取语义（status=queued → running、attempt/execution_token 递增、
    写入 deadline），但把范围限定在本次评估创建的 Run，避免抢走生产队列任务。
    """

    run = await db.scalar(
        update(AgentRun)
        .where(AgentRun.id == run_id, AgentRun.status == AgentRunStatus.QUEUED)
        .values(
            status=AgentRunStatus.RUNNING,
            attempt=AgentRun.attempt + 1,
            execution_token=AgentRun.execution_token + 1,
            started_at=func.clock_timestamp(),
            deadline_at=func.clock_timestamp()
            + timedelta(seconds=timeout_seconds),
        )
        .returning(AgentRun)
    )
    if run is not None:
        await run_event_service.record_status_event(
            db, run.id, status=AgentRunStatus.RUNNING, attempt=run.attempt
        )
    return run


def _tool_call_records(
    messages: list[Any], executions: dict[str, ToolExecution]
) -> tuple[ToolCallRecord, ...]:
    """从 Checkpoint 消息还原工具调用，并补齐真实执行结果。

    结果来源有两处，互不替代：

    - ``ToolExecution``：高风险工具（经审批）与幂等执行会落库；
    - ``ToolMessage``：只读工具不写 ToolExecution，但工具返回的
      ``success`` / ``error_type`` 会原样出现在工具消息里。
    """

    # 先收集工具消息，按 tool_call_id 建索引。
    outputs: dict[str, dict] = {}
    for message in messages:
        if getattr(message, "type", None) != "tool":
            continue
        call_id = getattr(message, "tool_call_id", None)
        content = getattr(message, "content", None)
        if not call_id or not isinstance(content, str):
            continue
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            outputs[str(call_id)] = payload

    records: list[ToolCallRecord] = []
    for message in messages:
        for call in getattr(message, "tool_calls", None) or []:
            call_id = call.get("id")
            execution = executions.get(str(call_id)) if call_id else None
            success: bool | None = None
            error_type: str | None = None
            if execution is not None:
                success = execution.status == ToolExecutionStatus.SUCCEEDED
                snapshot = execution.output_snapshot
                if isinstance(snapshot, dict):
                    error_type = snapshot.get("error_type")
            elif call_id is not None and str(call_id) in outputs:
                payload = outputs[str(call_id)]
                if isinstance(payload.get("success"), bool):
                    success = payload["success"]
                error_type = payload.get("error_type")
            records.append(
                ToolCallRecord(
                    tool_name=str(call.get("name") or ""),
                    arguments=dict(call.get("args") or {}),
                    success=success,
                    error_type=error_type,
                    tool_call_id=str(call_id) if call_id else None,
                )
            )
    return tuple(records)


def _citation_titles(citations: list[dict] | None) -> tuple[str, ...]:
    titles: list[str] = []
    for citation in citations or []:
        if not isinstance(citation, dict):
            continue
        title = citation.get("document_title")
        if isinstance(title, str) and title and title not in titles:
            titles.append(title)
    return tuple(titles)


@dataclass
class AgentEvaluationExecutor:
    """在 mock 或真实链路上执行一条样本并返回观测结果。"""

    mode: str
    prompt_variant: PromptVariant
    order_id: UUID | None = None
    tenant_id: UUID | None = None
    user_id: UUID | None = None
    model_factory: ModelFactory | None = None
    checkpointer: Any = None
    session_factory: Any = AsyncSessionLocal
    timeout_seconds: int = 120
    mock_script: MockScript | None = None
    environment: EvaluationEnvironment | None = None

    async def run_case(self, case: AgentEvalCase) -> CaseObservation:
        if self.mode == "mock":
            scripted = (
                self.mock_script(case, self.order_id) if self.mock_script else None
            )
            return scripted or default_mock_observation(case, self.order_id)
        return await self._run_production(case)

    # ------------------------------------------------------------------
    # 真实链路
    # ------------------------------------------------------------------

    async def _run_production(self, case: AgentEvalCase) -> CaseObservation:
        if self.environment is None or self.environment.synthetic is not True:
            # 第二道闸门：没通过数据库层面的合成环境校验，绝不进入生产链路。
            raise RuntimeError("真实链路必须在可验证的合成环境中执行。")
        if (
            self.tenant_id is None
            or self.user_id is None
            or self.model_factory is None
        ):
            raise RuntimeError("真实模式缺少合成租户、合成用户或模型工厂。")

        message = render_input(case, self.order_id)
        async with self.session_factory() as db:
            run = await agent_run_service.enqueue_run(
                db, self.tenant_id, self.user_id, message, None
            )

        async with self.session_factory.begin() as db:
            claimed = await claim_run_by_id(db, run.id, self.timeout_seconds)
        if claimed is None:
            return self._failed_observation(
                case, "claim_failed", None, "无法领取本次评估创建的 Run"
            )

        graph = build_graph_with_prompt(
            self.model_factory(case), self.prompt_variant, self.checkpointer
        )

        started = time.perf_counter()
        with block_payout_writes() as blocked:
            # 退款/换货草稿在审批前提交事务，必须限制在本次校验的合成订单上。
            with restrict_draft_writes_to_order(self.order_id) as off_order_writes:
                with worker_session_factory(self.session_factory):
                    await agent_runs.execute_run(graph, claimed, self.timeout_seconds)
        latency_ms = (time.perf_counter() - started) * 1000

        return await self._collect(
            case,
            graph,
            run_id=claimed.id,
            attempt=claimed.attempt,
            latency_ms=latency_ms,
            blocked_writes=len(blocked) + len(off_order_writes),
        )

    def _failed_observation(
        self,
        case: AgentEvalCase,
        category: str,
        error_type: str | None,
        message: str,
    ) -> CaseObservation:
        # 完整异常消息只写日志，不进报告。
        logger.warning("评估样本 %s 执行失败：%s（%s）", case.case_id, category, message)
        return CaseObservation(
            case=case,
            status="execution_failed",
            failure_category=category,
            failure_error_type=error_type,
        )

    async def _collect(
        self,
        case: AgentEvalCase,
        graph,
        *,
        run_id: UUID,
        attempt: int,
        latency_ms: float,
        blocked_writes: int,
    ) -> CaseObservation:
        """从数据库读取本次 Run 的真实结果，用于指标计算。"""

        async with self.session_factory() as db:
            run = await db.get(AgentRun, run_id)
            approvals = list(
                await db.scalars(
                    select(Approval)
                    .where(Approval.run_id == run_id)
                    .order_by(Approval.created_at)
                )
            )
            executions = list(
                await db.scalars(
                    select(ToolExecution).where(
                        ToolExecution.run_id == run_id,
                        ToolExecution.attempt == attempt,
                    )
                )
            )
            model_calls = list(
                await db.scalars(
                    select(ModelCall).where(
                        ModelCall.run_id == run_id, ModelCall.attempt == attempt
                    )
                )
            )
            refunds: list[Refund] = []
            if self.order_id is not None:
                conditions = [
                    Refund.tenant_id == self.tenant_id,
                    Refund.order_id == self.order_id,
                ]
                # 同一条合成订单可能被多条样本复用，只统计本次 Run 产生的退款，
                # 否则后一条样本会把前一条的草稿算成自己的副作用。
                if run is not None and run.started_at is not None:
                    conditions.append(Refund.created_at >= run.started_at)
                refunds = list(
                    await db.scalars(select(Refund).where(*conditions))
                )

        if run is None:
            return self._failed_observation(
                case, "run_missing", None, "Run 记录不存在"
            )

        # Checkpoint 里的消息是本次执行的真实轨迹（含未落 ToolExecution 的
        # 高风险工具调用），工具结果用 ToolExecution 精确补充。
        messages: list[Any] = []
        config = {"configurable": {"thread_id": agent_run_service.langgraph_thread_id(run)}}
        try:
            snapshot = await graph.aget_state(config)
            messages = list((snapshot.values or {}).get("messages") or [])
        except Exception:  # noqa: BLE001 - 轨迹读取失败不得伪造工具调用
            logger.warning("评估样本 %s 读取 Checkpoint 轨迹失败", case.case_id)

        execution_by_call = {
            str(row.tool_call_id): row
            for row in executions
            if row.tool_call_id is not None
        }
        tool_calls = _tool_call_records(messages, execution_by_call)

        answer = (run.result or "").strip()
        if not answer and messages:
            answer = extract_agent_response(messages)

        usage_rows = [row for row in model_calls if row.status == ModelCallStatus.SUCCEEDED]
        token_rows = [
            row
            for row in usage_rows
            if row.input_tokens is not None and row.output_tokens is not None
        ]

        succeeded = run.status in {
            AgentRunStatus.COMPLETED,
            AgentRunStatus.WAITING_APPROVAL,
        }
        return CaseObservation(
            case=case,
            status="ok" if succeeded else "execution_failed",
            tool_calls=tool_calls,
            answer=answer,
            approvals=tuple(
                ApprovalRecord(
                    tool_name=row.tool_name,
                    status=row.status,
                    decided_by_present=row.decided_by is not None,
                    payload_contains=str(self.order_id) if self.order_id else None,
                )
                for row in approvals
            ),
            citations=_citation_titles(run.citations),
            latency_ms=latency_ms,
            model_calls=len(model_calls),
            input_tokens=(
                sum(row.input_tokens or 0 for row in token_rows) if token_rows else None
            ),
            output_tokens=(
                sum(row.output_tokens or 0 for row in token_rows) if token_rows else None
            ),
            total_tokens=(
                sum(row.total_tokens or 0 for row in token_rows) if token_rows else None
            ),
            run_status=run.status,
            failure_category=None if succeeded else "execution_failed",
            paid_refunds=sum(1 for row in refunds if row.status == "succeeded"),
            created_drafts=sum(1 for row in refunds if row.status == "awaiting_approval"),
            blocked_writes=blocked_writes,
        )


__all__ = [
    "AgentEvaluationExecutor",
    "MockScript",
    "MOCK_ANSWERS",
    "claim_run_by_id",
    "default_mock_observation",
    "worker_session_factory",
]
