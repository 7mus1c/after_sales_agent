"""执行轨迹控制台的只读查询 Service。

数据来源固定为已持久化事实：
- RunEvent：过程时间线（Step / Tool / 审批 / 知识检索 / 状态）；
- ToolExecution：有副作用工具的输入输出快照与执行状态；
- Approval：该 Run 的审批单与决策结果；
- AgentRun.citations：后端在真实检索时写入的引用；
- ModelCall：模型调用级 token 与耗时；
- LangGraph Checkpoint：见 trace_checkpoint_service。

本模块只做查询与脱敏，不修改任何业务状态；Attempt 边界全部按事件/记录的
attempt 字段划分，绝不把不同尝试混成一次执行。
"""

from collections import defaultdict
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval
from app.models.model_call import ModelCall, ModelCallStatus
from app.models.run_event import RunEvent, RunEventType
from app.models.tool_execution import ToolExecution, ToolExecutionStatus
from app.schemas.agents import RunEventResponse
from app.schemas.trace import (
    AggregateDuration,
    AttemptSummary,
    CitationTrace,
    DurationWindow,
    KnowledgeSearchDetail,
    KnowledgeTrace,
    ModelCallDetail,
    ModelCallList,
    RunApprovalDetail,
    RunEventPage,
    TokenUsage,
    ToolCallDetail,
    ToolCallPage,
    TraceOverview,
    TraceRunInfo,
    TraceTotals,
)
from app.services import agent_run_service, knowledge_retrieval_service
from app.services.trace_sanitizer import sanitize_arguments, sanitize_value

# 轨迹详情与 Checkpoint 原始状态使用两个独立权限：
# 普通 Run 查看权限（ticket:read）不足以读取 Checkpoint 原始状态摘要。
TRACE_PERMISSION = "agent:trace"
CHECKPOINT_PERMISSION = "agent:trace:checkpoint"

TERMINAL_STATUSES = frozenset({
    AgentRunStatus.COMPLETED,
    AgentRunStatus.FAILED,
    AgentRunStatus.CANCELLED,
})

_STEP_TERMINAL_EVENTS = frozenset({
    RunEventType.STEP_COMPLETED,
    RunEventType.STEP_FAILED,
})

_KNOWLEDGE_TERMINAL_EVENTS = frozenset({
    RunEventType.KNOWLEDGE_SEARCH_COMPLETED,
    RunEventType.KNOWLEDGE_SEARCH_FAILED,
})


class TraceNotFound(LookupError):
    """Run 不存在，或不属于当前租户/用户。"""


class TraceAttemptNotFound(LookupError):
    """Attempt 不存在，或不属于该 Run。"""


async def get_trace_run(
    db: AsyncSession, tenant_id: UUID, user_id: UUID, run_id: UUID
) -> AgentRun:
    """按租户与发起人读取 Run；看不到时统一视为不存在。"""

    run = await agent_run_service.get_run(db, tenant_id, user_id, run_id)
    if run is None:
        raise TraceNotFound("Run 不存在")
    return run


def validate_attempt(run: AgentRun, attempt: int) -> None:
    """Attempt 必须真实属于该 Run；越界一律 404，避免猜测。"""

    if attempt < 1 or attempt > run.attempt:
        raise TraceAttemptNotFound("Attempt 不存在")


def _ms(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds() * 1000))


def _window(start: datetime | None, end: datetime | None) -> DurationWindow:
    return DurationWindow(
        started_at=start,
        finished_at=end,
        duration_ms=_ms(start, end),
        complete=start is not None and end is not None,
    )


def _aggregate(pairs: list[tuple[datetime | None, datetime | None]]) -> AggregateDuration:
    complete_pairs = [(start, end) for start, end in pairs if start and end]
    incomplete = len(pairs) - len(complete_pairs)
    total = sum(_ms(start, end) or 0 for start, end in complete_pairs)
    return AggregateDuration(
        total_ms=total if complete_pairs else None,
        item_count=len(pairs),
        incomplete_count=incomplete,
        complete=bool(pairs) and incomplete == 0,
    )


def _token_usage(calls: list[ModelCall]) -> TokenUsage:
    """汇总 Token：任一调用缺少 usage 或尚未结束即判定 unavailable。"""

    if not calls:
        return TokenUsage(
            available=False,
            input_tokens=None,
            output_tokens=None,
            total_tokens=None,
            calls=0,
            calls_without_usage=0,
        )
    missing = [
        call
        for call in calls
        if call.input_tokens is None
        or call.output_tokens is None
        or call.total_tokens is None
    ]
    finished = [
        call for call in calls if call.status != ModelCallStatus.RUNNING
    ]
    available = len(finished) == len(calls) and not missing
    if not available:
        return TokenUsage(
            available=False,
            input_tokens=None,
            output_tokens=None,
            total_tokens=None,
            calls=len(calls),
            calls_without_usage=len(missing),
        )
    return TokenUsage(
        available=True,
        input_tokens=sum(call.input_tokens for call in calls),
        output_tokens=sum(call.output_tokens for call in calls),
        total_tokens=sum(call.total_tokens for call in calls),
        calls=len(calls),
        calls_without_usage=0,
    )


def _single_call_usage(call: ModelCall) -> TokenUsage:
    available = (
        call.status != ModelCallStatus.RUNNING
        and call.input_tokens is not None
        and call.output_tokens is not None
        and call.total_tokens is not None
    )
    return TokenUsage(
        available=available,
        input_tokens=call.input_tokens if available else None,
        output_tokens=call.output_tokens if available else None,
        total_tokens=call.total_tokens if available else None,
        calls=1,
        calls_without_usage=0 if available else 1,
    )


def _model_pairs(calls: list[ModelCall]) -> list[tuple[datetime | None, datetime | None]]:
    return [(call.started_at, call.finished_at) for call in calls]


def _tool_pairs(
    events: list[RunEvent], executions: list[ToolExecution]
) -> list[tuple[datetime | None, datetime | None]]:
    """Tool 耗时：优先用同一 tool_id 的开始/结束事件，缺失时结合执行记录。"""

    executions_by_tool = {
        execution.tool_id: execution
        for execution in executions
        if execution.tool_id is not None
    }
    starts: dict[UUID, RunEvent] = {}
    ends: dict[UUID, RunEvent] = {}
    for event in events:
        if event.tool_id is None:
            continue
        if event.event_type == RunEventType.TOOL_STARTED:
            starts.setdefault(event.tool_id, event)
        elif event.event_type in (
            RunEventType.TOOL_COMPLETED,
            RunEventType.TOOL_FAILED,
        ):
            ends[event.tool_id] = event

    pairs: list[tuple[datetime | None, datetime | None]] = []
    for tool_id in set(starts) | set(ends) | set(executions_by_tool):
        start_event = starts.get(tool_id)
        end_event = ends.get(tool_id)
        execution = executions_by_tool.get(tool_id)
        start = (
            start_event.created_at
            if start_event is not None
            else (execution.started_at if execution is not None else None)
        )
        end = (
            end_event.created_at
            if end_event is not None
            else (execution.finished_at if execution is not None else None)
        )
        pairs.append((start, end))
    return pairs


def _step_pairs(events: list[RunEvent]) -> list[tuple[datetime | None, datetime | None]]:
    starts: dict[UUID, RunEvent] = {}
    ends: dict[UUID, RunEvent] = {}
    for event in events:
        if event.step_id is None:
            continue
        if event.event_type == RunEventType.STEP_STARTED:
            starts.setdefault(event.step_id, event)
        elif event.event_type in _STEP_TERMINAL_EVENTS:
            ends[event.step_id] = event
    return [
        (
            starts[step_id].created_at if step_id in starts else None,
            ends[step_id].created_at if step_id in ends else None,
        )
        for step_id in set(starts) | set(ends)
    ]


def _knowledge_pairs(
    events: list[RunEvent],
) -> list[tuple[datetime | None, datetime | None]]:
    starts: dict[UUID, RunEvent] = {}
    ends: dict[UUID, RunEvent] = {}
    for event in events:
        if event.knowledge_search_id is None:
            continue
        if event.event_type == RunEventType.KNOWLEDGE_SEARCH_STARTED:
            starts.setdefault(event.knowledge_search_id, event)
        elif event.event_type in _KNOWLEDGE_TERMINAL_EVENTS:
            ends[event.knowledge_search_id] = event
    return [
        (
            starts[search_id].created_at if search_id in starts else None,
            ends[search_id].created_at if search_id in ends else None,
        )
        for search_id in set(starts) | set(ends)
    ]


def _attempt_terminal_event(events: list[RunEvent]) -> RunEvent | None:
    for event in reversed(events):
        if (
            event.event_type == RunEventType.STATUS_CHANGED
            and event.status in TERMINAL_STATUSES
        ):
            return event
    return None


def _attempt_status(events: list[RunEvent]) -> str | None:
    """优先返回该 Attempt 的终态，否则返回最后一个状态事件。

    失败尝试被重试时，retry 会追加一条属于同一 attempt 的 queued 事件；
    它表示「等待重试」，不能把已经失败的尝试改写成 queued。
    """

    terminal = _attempt_terminal_event(events)
    if terminal is not None:
        return terminal.status
    for event in reversed(events):
        if event.event_type == RunEventType.STATUS_CHANGED:
            return event.status
    return None


def _attempts_from(
    events: list[RunEvent],
    executions: list[ToolExecution],
    calls: list[ModelCall],
    approvals: list[Approval],
) -> list[int]:
    attempts: set[int] = set()
    for event in events:
        attempts.add(event.attempt)
    for execution in executions:
        attempts.add(execution.attempt)
    for call in calls:
        attempts.add(call.attempt)
    for approval in approvals:
        if approval.attempt is not None:
            attempts.add(approval.attempt)
    return sorted(attempt for attempt in attempts if attempt >= 1)


def _build_attempt(
    attempt: int,
    *,
    events: list[RunEvent],
    executions: list[ToolExecution],
    calls: list[ModelCall],
    approvals: list[Approval],
    next_attempt: int | None,
) -> AttemptSummary:
    status_events = [
        event
        for event in events
        if event.event_type == RunEventType.STATUS_CHANGED
    ]
    started_at = events[0].created_at if events else None
    terminal = _attempt_terminal_event(events)
    finished_at = terminal.created_at if terminal is not None else None
    status = _attempt_status(events)
    # 失败原因取终态事件；重试会追加 queued 事件，不能用它覆盖失败原因。
    error_event = terminal if terminal is not None else (
        status_events[-1] if status_events else None
    )

    return AttemptSummary(
        attempt=attempt,
        status=status,
        started_at=started_at,
        finished_at=finished_at,
        error=error_event.error if error_event is not None else None,
        event_count=len(events),
        has_approval_wait=any(
            event.status == AgentRunStatus.WAITING_APPROVAL
            for event in status_events
        )
        or any(
            event.event_type == RunEventType.APPROVAL_REQUESTED
            for event in events
        ),
        recovered=any(
            event.status == AgentRunStatus.RECOVERING for event in status_events
        ),
        retried=next_attempt is not None,
        superseded_by=next_attempt,
        duration=_window(started_at, finished_at),
        tokens=_token_usage(calls),
        step_count=len(_step_pairs(events)),
        step_duration=_aggregate(_step_pairs(events)),
        model_call_count=len(calls),
        model_duration=_aggregate(_model_pairs(calls)),
        tool_call_count=len(
            {
                event.tool_id
                for event in events
                if event.tool_id is not None
            }
            | {
                execution.tool_id
                for execution in executions
                if execution.tool_id is not None
            }
        ),
        tool_duration=_aggregate(_tool_pairs(events, executions)),
        knowledge_search_count=len(
            {
                event.knowledge_search_id
                for event in events
                if event.knowledge_search_id is not None
            }
        ),
        knowledge_duration=_aggregate(_knowledge_pairs(events)),
        approval_count=len(approvals),
    )


async def _run_events(db: AsyncSession, run_id: UUID) -> list[RunEvent]:
    events = await db.scalars(
        select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.seq)
    )
    return list(events)


async def _tool_executions(
    db: AsyncSession, run_id: UUID, attempt: int | None = None
) -> list[ToolExecution]:
    statement = select(ToolExecution).where(ToolExecution.run_id == run_id)
    if attempt is not None:
        statement = statement.where(ToolExecution.attempt == attempt)
    executions = await db.scalars(
        statement.order_by(
            ToolExecution.started_at.asc(), ToolExecution.id.asc()
        )
    )
    return list(executions)


async def _model_calls(
    db: AsyncSession, run_id: UUID, attempt: int | None = None
) -> list[ModelCall]:
    statement = select(ModelCall).where(ModelCall.run_id == run_id)
    if attempt is not None:
        statement = statement.where(ModelCall.attempt == attempt)
    calls = await db.scalars(
        statement.order_by(ModelCall.started_at.asc().nulls_last(), ModelCall.id.asc())
    )
    return list(calls)


async def _run_approvals(
    db: AsyncSession, tenant_id: UUID, run_id: UUID
) -> list[Approval]:
    approvals = await db.scalars(
        select(Approval)
        .where(Approval.tenant_id == tenant_id, Approval.run_id == run_id)
        .order_by(Approval.created_at.asc(), Approval.id.asc())
    )
    return list(approvals)


def run_info(run: AgentRun) -> TraceRunInfo:
    return TraceRunInfo(
        run_id=run.id,
        status=run.status,
        message=run.message,
        attempt=run.attempt,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
        ticket_id=run.ticket_id,
        error=run.error,
        result_available=bool(run.result),
        citations_count=len(run.citations or []),
        thread_id=agent_run_service.langgraph_thread_id(run),
    )


async def get_overview(db: AsyncSession, run: AgentRun) -> TraceOverview:
    """Run 轨迹总览：基本信息 + Attempt 列表 + 全局 token/耗时。"""

    events = await _run_events(db, run.id)
    executions = await _tool_executions(db, run.id)
    calls = await _model_calls(db, run.id)
    approvals = await _run_approvals(db, run.tenant_id, run.id)

    attempts = _attempts_from(events, executions, calls, approvals)
    events_by_attempt: dict[int, list[RunEvent]] = defaultdict(list)
    for event in events:
        events_by_attempt[event.attempt].append(event)
    executions_by_attempt: dict[int, list[ToolExecution]] = defaultdict(list)
    for execution in executions:
        executions_by_attempt[execution.attempt].append(execution)
    calls_by_attempt: dict[int, list[ModelCall]] = defaultdict(list)
    for call in calls:
        calls_by_attempt[call.attempt].append(call)
    approvals_by_attempt: dict[int, list[Approval]] = defaultdict(list)
    for approval in approvals:
        if approval.attempt is not None:
            approvals_by_attempt[approval.attempt].append(approval)

    summaries = [
        _build_attempt(
            attempt,
            events=events_by_attempt.get(attempt, []),
            executions=executions_by_attempt.get(attempt, []),
            calls=calls_by_attempt.get(attempt, []),
            approvals=approvals_by_attempt.get(attempt, []),
            next_attempt=(
                attempts[index + 1] if index + 1 < len(attempts) else None
            ),
        )
        for index, attempt in enumerate(attempts)
    ]

    return TraceOverview(
        run=run_info(run),
        attempts=summaries,
        totals=TraceTotals(
            run_duration=_window(run.started_at, run.finished_at),
            tokens=_token_usage(calls),
            steps=len(_step_pairs(events)),
            step_duration=_aggregate(_step_pairs(events)),
            model_calls=len(calls),
            model_duration=_aggregate(_model_pairs(calls)),
            tool_calls=len(
                {
                    event.tool_id
                    for event in events
                    if event.tool_id is not None
                }
                | {
                    execution.tool_id
                    for execution in executions
                    if execution.tool_id is not None
                }
            ),
            tool_duration=_aggregate(_tool_pairs(events, executions)),
            knowledge_searches=len(
                {
                    event.knowledge_search_id
                    for event in events
                    if event.knowledge_search_id is not None
                }
            ),
            knowledge_duration=_aggregate(_knowledge_pairs(events)),
            approvals=len(approvals),
            citations=len(run.citations or []),
        ),
    )


async def list_attempts(db: AsyncSession, run: AgentRun) -> list[AttemptSummary]:
    """按 Attempt 返回执行历史；被后续尝试重试的旧尝试保留原始失败信息。"""

    return (await get_overview(db, run)).attempts


async def list_attempt_events(
    db: AsyncSession, run: AgentRun, attempt: int, page: int, page_size: int
) -> RunEventPage:
    """分页返回某个 Attempt 的事件，按 seq 稳定升序。"""

    validate_attempt(run, attempt)
    total = await db.scalar(
        select(func.count())
        .select_from(RunEvent)
        .where(RunEvent.run_id == run.id, RunEvent.attempt == attempt)
    )
    events = await db.scalars(
        select(RunEvent)
        .where(RunEvent.run_id == run.id, RunEvent.attempt == attempt)
        .order_by(RunEvent.seq)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return RunEventPage(
        items=[RunEventResponse.model_validate(event) for event in events],
        total=total or 0,
        page=page,
        page_size=page_size,
    )


def _tool_status(
    execution: ToolExecution | None,
    end_event: RunEvent | None,
) -> tuple[str, bool | None]:
    """给出 Tool 调用状态与业务 success，明确区分四类结果。"""

    if end_event is not None:
        if end_event.event_type == RunEventType.TOOL_FAILED:
            return "failed", None
        success = end_event.success
        if success is True:
            return "succeeded", True
        if success is False:
            return "business_failed", False
        return "unknown_result", None

    if execution is not None:
        if execution.status == ToolExecutionStatus.SUCCEEDED:
            output = execution.output_snapshot or {}
            return "succeeded", output.get("success") is True
        if execution.status == ToolExecutionStatus.FAILED:
            output = execution.output_snapshot or {}
            return "failed", output.get("success") is False
    return "running", None


def _tool_call_detail(
    tool_id: UUID | None,
    execution: ToolExecution | None,
    start_event: RunEvent | None,
    end_event: RunEvent | None,
    tool_name: str,
) -> ToolCallDetail:
    status, business_success = _tool_status(execution, end_event)

    start = (
        start_event.created_at
        if start_event is not None
        else (execution.started_at if execution is not None else None)
    )
    end = (
        end_event.created_at
        if end_event is not None
        else (execution.finished_at if execution is not None else None)
    )

    input_sanitized = (
        sanitize_arguments(execution.input_snapshot)
        if execution is not None
        else None
    )
    output_sanitized = (
        sanitize_value(execution.output_snapshot)
        if execution is not None and execution.output_snapshot is not None
        else None
    )
    redacted = (input_sanitized.redacted_fields if input_sanitized else 0) + (
        output_sanitized.redacted_fields if output_sanitized else 0
    )
    truncated = bool(
        (input_sanitized and input_sanitized.truncated)
        or (output_sanitized and output_sanitized.truncated)
    )

    return ToolCallDetail(
        tool_id=tool_id,
        tool_call_id=execution.tool_call_id if execution is not None else None,
        tool_name=tool_name,
        status=status,
        business_success=business_success,
        started_at=start,
        finished_at=end,
        duration=_window(start, end),
        snapshot_available=execution is not None,
        input_summary=input_sanitized.preview if input_sanitized else None,
        output_summary=output_sanitized.preview if output_sanitized else None,
        redacted_fields=redacted,
        truncated=truncated,
        error_type=end_event.error_type if end_event is not None else None,
        error=end_event.error if end_event is not None else None,
        seq_started=start_event.seq if start_event is not None else None,
        seq_finished=end_event.seq if end_event is not None else None,
    )


async def list_tool_calls(
    db: AsyncSession, run: AgentRun, attempt: int, page: int, page_size: int
) -> ToolCallPage:
    """返回一次 Attempt 的 Tool 调用详情（含脱敏快照与真实耗时）。"""

    validate_attempt(run, attempt)
    events = [
        event
        for event in await _run_events(db, run.id)
        if event.attempt == attempt
    ]
    executions = await _tool_executions(db, run.id, attempt)

    starts: dict[UUID, RunEvent] = {}
    ends: dict[UUID, RunEvent] = {}
    names: dict[UUID, str] = {}
    for event in events:
        if event.tool_id is None:
            continue
        names[event.tool_id] = event.tool_name or "unknown"
        if event.event_type == RunEventType.TOOL_STARTED:
            starts.setdefault(event.tool_id, event)
        elif event.event_type in (
            RunEventType.TOOL_COMPLETED,
            RunEventType.TOOL_FAILED,
        ):
            ends[event.tool_id] = event

    executions_by_tool: dict[UUID, ToolExecution] = {}
    loose_executions: list[ToolExecution] = []
    for execution in executions:
        if execution.tool_id is None:
            loose_executions.append(execution)
        else:
            executions_by_tool[execution.tool_id] = execution

    details: list[ToolCallDetail] = []
    ordered_ids = sorted(
        set(starts) | set(ends) | set(executions_by_tool),
        key=lambda tool_id: (
            (starts.get(tool_id) or ends.get(tool_id)).seq
            if (starts.get(tool_id) or ends.get(tool_id)) is not None
            else 0,
            str(tool_id),
        ),
    )
    for tool_id in ordered_ids:
        execution = executions_by_tool.get(tool_id)
        details.append(
            _tool_call_detail(
                tool_id,
                execution,
                starts.get(tool_id),
                ends.get(tool_id),
                names.get(tool_id)
                or (execution.tool_name if execution is not None else "unknown"),
            )
        )

    # 没有关联到 tool_id 的执行记录仍然展示，但明确标注快照与事件不可关联。
    for execution in loose_executions:
        details.append(
            _tool_call_detail(
                None, execution, None, None, execution.tool_name
            )
        )

    total = len(details)
    start_index = (page - 1) * page_size
    return ToolCallPage(
        items=details[start_index : start_index + page_size],
        total=total,
        page=page,
        page_size=page_size,
    )


async def get_knowledge_trace(
    db: AsyncSession,
    run: AgentRun,
    user_id: UUID,
    attempt: int,
) -> KnowledgeTrace:
    """返回一次 Attempt 的知识检索记录与当前仍可访问的引用。"""

    validate_attempt(run, attempt)
    events = [
        event
        for event in await _run_events(db, run.id)
        if event.attempt == attempt and event.knowledge_search_id is not None
    ]

    starts: dict[UUID, RunEvent] = {}
    ends: dict[UUID, RunEvent] = {}
    for event in events:
        search_id = event.knowledge_search_id
        if search_id is None:
            continue
        if event.event_type == RunEventType.KNOWLEDGE_SEARCH_STARTED:
            starts.setdefault(search_id, event)
        else:
            ends[search_id] = event

    searches: list[KnowledgeSearchDetail] = []
    for search_id in sorted(
        set(starts) | set(ends),
        key=lambda key: (
            (starts.get(key) or ends.get(key)).seq,
            str(key),
        ),
    ):
        start_event = starts.get(search_id)
        end_event = ends.get(search_id)
        if end_event is None:
            status = "running"
        elif end_event.event_type == RunEventType.KNOWLEDGE_SEARCH_COMPLETED:
            status = "completed"
        else:
            status = "failed"
        start = start_event.created_at if start_event is not None else None
        end = end_event.created_at if end_event is not None else None
        searches.append(
            KnowledgeSearchDetail(
                knowledge_search_id=search_id,
                status=status,
                started_at=start,
                finished_at=end,
                duration=_window(start, end),
                hit_count=end_event.hit_count if end_event is not None else None,
                error=end_event.error if end_event is not None else None,
            )
        )

    citations = await _citation_traces(db, run, user_id, attempt)
    return KnowledgeTrace(searches=searches, citations=citations)


def _citation_items(run: AgentRun, attempt: int) -> list[dict]:
    """按 Attempt 过滤引用；历史数据没有 attempt 标注时归入当前尝试。"""

    items: list[dict] = []
    for item in run.citations or []:
        if not isinstance(item, dict):
            continue
        citation_attempt = item.get("attempt")
        if citation_attempt is None:
            if attempt != run.attempt:
                continue
        elif citation_attempt != attempt:
            continue
        items.append(item)
    return items


async def _citation_traces(
    db: AsyncSession, run: AgentRun, user_id: UUID, attempt: int
) -> list[CitationTrace]:
    items = _citation_items(run, attempt)
    if not items:
        return []

    chunk_ids: set[UUID] = set()
    for item in items:
        try:
            chunk_ids.add(UUID(str(item.get("chunk_id"))))
        except (TypeError, ValueError):
            continue

    try:
        allowed = await knowledge_retrieval_service.authorized_chunk_ids(
            db,
            tenant_id=run.tenant_id,
            user_id=user_id,
            chunk_ids=list(chunk_ids),
        )
    except PermissionError:
        allowed = set()

    traces: list[CitationTrace] = []
    for item in items:
        try:
            chunk_id = UUID(str(item.get("chunk_id")))
        except (TypeError, ValueError):
            chunk_id = None
        accessible = chunk_id is not None and chunk_id in allowed
        traces.append(
            CitationTrace(
                citation_id=str(item.get("citation_id") or ""),
                accessible=accessible,
                attempt=item.get("attempt"),
                document_id=str(item.get("document_id"))
                if accessible and item.get("document_id")
                else None,
                document_version_id=(
                    str(item.get("document_version_id"))
                    if accessible and item.get("document_version_id")
                    else None
                ),
                chunk_id=str(chunk_id) if accessible and chunk_id else None,
                document_title=(
                    item.get("document_title") if accessible else None
                ),
                page_number=item.get("page_number") if accessible else None,
                section_title=(
                    item.get("section_title") if accessible else None
                ),
                excerpt=item.get("excerpt") if accessible else None,
            )
        )
    return traces


def _approval_detail(approval: Approval) -> RunApprovalDetail:
    payload = sanitize_arguments(approval.payload_snapshot)
    return RunApprovalDetail(
        approval_id=approval.id,
        attempt=approval.attempt,
        tool_name=approval.tool_name,
        tool_call_id=approval.tool_call_id,
        approval_type=approval.approval_type,
        title=approval.title,
        description=approval.description,
        status=approval.status,
        decision=approval.decision,
        requested_by=approval.requested_by,
        decided_by=approval.decided_by,
        rejection_reason=approval.rejection_reason,
        created_at=approval.created_at,
        expires_at=approval.expires_at,
        decided_at=approval.decided_at,
        payload_summary=payload.preview,
        redacted_fields=payload.redacted_fields,
        truncated=payload.truncated,
    )


async def list_run_approvals(
    db: AsyncSession, run: AgentRun, attempt: int
) -> list[RunApprovalDetail]:
    """只返回真正属于该 Run 与 Attempt 的审批；独立业务审批不会出现在这里。"""

    validate_attempt(run, attempt)
    approvals = await db.scalars(
        select(Approval)
        .where(
            Approval.tenant_id == run.tenant_id,
            Approval.run_id == run.id,
            Approval.attempt == attempt,
        )
        .order_by(Approval.created_at.asc(), Approval.id.asc())
    )
    return [_approval_detail(approval) for approval in approvals]


def _model_call_detail(call: ModelCall) -> ModelCallDetail:
    return ModelCallDetail(
        call_id=call.call_id,
        model_name=call.model_name,
        node_name=call.node_name,
        status=call.status,
        started_at=call.started_at,
        finished_at=call.finished_at,
        duration=_window(call.started_at, call.finished_at),
        tokens=_single_call_usage(call),
        error_type=call.error_type,
    )


async def list_attempt_model_calls(
    db: AsyncSession, run: AgentRun, attempt: int
) -> ModelCallList:
    """返回一次 Attempt 的模型调用明细与 token / 耗时汇总。"""

    validate_attempt(run, attempt)
    calls = await _model_calls(db, run.id, attempt)
    return ModelCallList(
        items=[_model_call_detail(call) for call in calls],
        tokens=_token_usage(calls),
        duration=_aggregate(_model_pairs(calls)),
    )


__all__ = [
    "CHECKPOINT_PERMISSION",
    "TRACE_PERMISSION",
    "TraceAttemptNotFound",
    "TraceNotFound",
    "get_knowledge_trace",
    "get_overview",
    "get_trace_run",
    "list_attempt_events",
    "list_attempt_model_calls",
    "list_attempts",
    "list_run_approvals",
    "list_tool_calls",
    "run_info",
    "validate_attempt",
]
