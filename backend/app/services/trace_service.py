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
from app.services.trace_sanitizer import (
    FieldPolicy,
    sanitize_arguments,
    sanitize_text,
    sanitize_value,
)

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


def _interval_statements(
    run_id: UUID,
    id_column,
    start_types: frozenset[RunEventType],
    end_types: frozenset[RunEventType],
):
    """构造「按事件 ID 配对开始/结束时间」的数据库聚合查询。

    统计耗时不需要把整条 Run 的事件读进内存：在每个 Attempt 内按 step_id /
    tool_id / knowledge_search_id 分组，用 FILTER 聚合取开始与结束时间。
    """

    return (
        select(
            RunEvent.attempt,
            id_column.label("item_id"),
            func.min(RunEvent.created_at)
            .filter(RunEvent.event_type.in_(start_types))
            .label("started_at"),
            func.max(RunEvent.created_at)
            .filter(RunEvent.event_type.in_(end_types))
            .label("finished_at"),
        )
        .where(RunEvent.run_id == run_id, id_column.is_not(None))
        .group_by(RunEvent.attempt, id_column)
    )


async def _interval_rows(
    db: AsyncSession,
    run_id: UUID,
    id_column,
    start_types: frozenset[RunEventType],
    end_types: frozenset[RunEventType],
) -> list:
    statement = _interval_statements(run_id, id_column, start_types, end_types)
    return list((await db.execute(statement)).mappings().all())


def _group_pairs(
    rows: list,
) -> dict[int, list[tuple[datetime | None, datetime | None]]]:
    """把聚合行按 Attempt 分组为（开始, 结束）时间对。"""

    grouped: dict[int, list[tuple[datetime | None, datetime | None]]] = (
        defaultdict(list)
    )
    for row in rows:
        grouped[row["attempt"]].append((row["started_at"], row["finished_at"]))
    return grouped


async def _step_interval_rows(db: AsyncSession, run_id: UUID) -> list:
    return await _interval_rows(
        db, run_id, RunEvent.step_id, frozenset({RunEventType.STEP_STARTED}),
        _STEP_TERMINAL_EVENTS,
    )


async def _knowledge_interval_rows(db: AsyncSession, run_id: UUID) -> list:
    return await _interval_rows(
        db,
        run_id,
        RunEvent.knowledge_search_id,
        frozenset({RunEventType.KNOWLEDGE_SEARCH_STARTED}),
        _KNOWLEDGE_TERMINAL_EVENTS,
    )


async def _tool_interval_rows(db: AsyncSession, run_id: UUID) -> list:
    return await _interval_rows(
        db,
        run_id,
        RunEvent.tool_id,
        frozenset({RunEventType.TOOL_STARTED}),
        frozenset({
            RunEventType.TOOL_COMPLETED,
            RunEventType.TOOL_FAILED,
        }),
    )


def _tool_pairs_and_ids(
    tool_rows: list, executions: list[ToolExecution]
) -> tuple[
    dict[int, list[tuple[datetime | None, datetime | None]]],
    dict[int, set[UUID]],
]:
    """Tool 耗时优先用同一 tool_id 的开始/结束事件，缺失时结合执行记录。"""

    executions_by_key = {
        (execution.attempt, execution.tool_id): execution
        for execution in executions
        if execution.tool_id is not None
    }
    pairs: dict[int, list[tuple[datetime | None, datetime | None]]] = (
        defaultdict(list)
    )
    tool_ids: dict[int, set[UUID]] = defaultdict(set)
    for row in tool_rows:
        attempt = row["attempt"]
        tool_id = row["item_id"]
        execution = executions_by_key.get((attempt, tool_id))
        start = row["started_at"] or (
            execution.started_at if execution is not None else None
        )
        end = row["finished_at"] or (
            execution.finished_at if execution is not None else None
        )
        pairs[attempt].append((start, end))
        tool_ids[attempt].add(tool_id)
    return pairs, tool_ids



def _terminal_status_event(events: list[RunEvent]) -> RunEvent | None:
    for event in reversed(events):
        if event.status in TERMINAL_STATUSES:
            return event
    return None


def _attempt_numbers(
    stats: dict[int, dict],
    executions: list[ToolExecution],
    calls: list[ModelCall],
    approvals: list[Approval],
) -> list[int]:
    attempts: set[int] = set(stats)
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
    stats: dict | None,
    status_events: list[RunEvent],
    calls: list[ModelCall],
    approvals: list[Approval],
    step_pairs: list[tuple[datetime | None, datetime | None]],
    tool_pairs: list[tuple[datetime | None, datetime | None]],
    tool_ids: set[UUID],
    knowledge_pairs: list[tuple[datetime | None, datetime | None]],
    knowledge_count: int,
    next_attempt: int | None,
) -> AttemptSummary:
    # 终态优先：失败尝试被重试时会追加 queued 事件，不能覆盖失败结论与原因。
    terminal = _terminal_status_event(status_events)
    status = terminal.status if terminal is not None else (
        status_events[-1].status if status_events else None
    )
    error_event = terminal if terminal is not None else (
        status_events[-1] if status_events else None
    )
    started_at = stats["started_at"] if stats is not None else None
    if started_at is None and status_events:
        started_at = status_events[0].created_at
    finished_at = terminal.created_at if terminal is not None else None
    # 失败原因是异常信息，可能夹带用户输入；只脱敏后展示，不回流数据库。
    error = sanitize_text(
        error_event.error if error_event is not None else None
    )

    return AttemptSummary(
        attempt=attempt,
        status=status,
        started_at=started_at,
        finished_at=finished_at,
        error=error.preview,
        event_count=int(stats["event_count"]) if stats is not None else len(
            status_events
        ),
        has_approval_wait=bool(
            stats
            and (stats["waited"] or stats["approval_requested"])
        ),
        recovered=bool(stats and stats["recovered"]),
        retried=next_attempt is not None,
        superseded_by=next_attempt,
        duration=_window(started_at, finished_at),
        tokens=_token_usage(calls),
        step_count=len(step_pairs),
        step_duration=_aggregate(step_pairs),
        model_call_count=len(calls),
        model_duration=_aggregate(_model_pairs(calls)),
        tool_call_count=len(tool_ids),
        tool_duration=_aggregate(tool_pairs),
        knowledge_search_count=knowledge_count,
        knowledge_duration=_aggregate(knowledge_pairs),
        approval_count=len(approvals),
    )


async def _attempt_event_stats(db: AsyncSession, run_id: UUID) -> dict[int, dict]:
    """Attempt 级事件聚合：事件数、开始时间与审批/恢复标记。"""

    rows = (
        await db.execute(
            select(
                RunEvent.attempt,
                func.count().label("event_count"),
                func.min(RunEvent.created_at).label("started_at"),
                func.bool_or(
                    RunEvent.event_type == RunEventType.APPROVAL_REQUESTED
                ).label("approval_requested"),
                func.bool_or(
                    RunEvent.status == AgentRunStatus.WAITING_APPROVAL
                ).label("waited"),
                func.bool_or(
                    RunEvent.status == AgentRunStatus.RECOVERING
                ).label("recovered"),
            )
            .where(RunEvent.run_id == run_id)
            .group_by(RunEvent.attempt)
        )
    ).mappings().all()
    return {row["attempt"]: dict(row) for row in rows}


async def _status_events_by_attempt(
    db: AsyncSession, run_id: UUID
) -> dict[int, list[RunEvent]]:
    """只读取状态事件（每个 Attempt 数条），用于推导状态、终态与失败原因。"""

    events = await db.scalars(
        select(RunEvent)
        .where(
            RunEvent.run_id == run_id,
            RunEvent.event_type == RunEventType.STATUS_CHANGED,
        )
        .order_by(RunEvent.seq)
    )
    grouped: dict[int, list[RunEvent]] = defaultdict(list)
    for event in events:
        grouped[event.attempt].append(event)
    return grouped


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
    """Run 基本信息；message / error 是自由文本，统一走安全摘要再返回。"""

    # 用户原始消息与失败原因都可能夹带手机号、证件号等个人信息，
    # 展示前必须脱敏并限制长度；数据库中的原值保持不变。
    message = sanitize_text(run.message)
    error = sanitize_text(run.error)
    return TraceRunInfo(
        run_id=run.id,
        status=run.status,
        message=message.preview or "",
        attempt=run.attempt,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
        ticket_id=run.ticket_id,
        error=error.preview,
        result_available=bool(run.result),
        citations_count=len(run.citations or []),
        thread_id=agent_run_service.langgraph_thread_id(run),
    )


async def get_overview(db: AsyncSession, run: AgentRun) -> TraceOverview:
    """Run 轨迹总览：基本信息 + Attempt 列表 + 全局 token/耗时。

    统计不在内存中加载完整事件表：
    - 事件数、开始时间、审批/恢复标记由数据库分组聚合；
    - Step / Tool / Knowledge 耗时按事件 ID 在数据库中配对；
    - 只额外读取状态事件、ToolExecution、ModelCall 与 Approval 这些
      本身按 Run 规模受限的记录，避免 N+1 与全量事件反序列化。
    """

    stats = await _attempt_event_stats(db, run.id)
    status_events = await _status_events_by_attempt(db, run.id)
    step_rows = await _step_interval_rows(db, run.id)
    tool_rows = await _tool_interval_rows(db, run.id)
    knowledge_rows = await _knowledge_interval_rows(db, run.id)
    executions = await _tool_executions(db, run.id)
    calls = await _model_calls(db, run.id)
    approvals = await _run_approvals(db, run.tenant_id, run.id)

    step_pairs = _group_pairs(step_rows)
    knowledge_pairs = _group_pairs(knowledge_rows)
    tool_pairs, tool_ids = _tool_pairs_and_ids(tool_rows, executions)

    knowledge_counts: dict[int, int] = defaultdict(int)
    for row in knowledge_rows:
        knowledge_counts[row["attempt"]] += 1

    calls_by_attempt: dict[int, list[ModelCall]] = defaultdict(list)
    for call in calls:
        calls_by_attempt[call.attempt].append(call)
    approvals_by_attempt: dict[int, list[Approval]] = defaultdict(list)
    for approval in approvals:
        if approval.attempt is not None:
            approvals_by_attempt[approval.attempt].append(approval)

    attempts = _attempt_numbers(stats, executions, calls, approvals)
    summaries = [
        _build_attempt(
            attempt,
            stats=stats.get(attempt),
            status_events=status_events.get(attempt, []),
            calls=calls_by_attempt.get(attempt, []),
            approvals=approvals_by_attempt.get(attempt, []),
            step_pairs=step_pairs.get(attempt, []),
            tool_pairs=tool_pairs.get(attempt, []),
            tool_ids=tool_ids.get(attempt, set()),
            knowledge_pairs=knowledge_pairs.get(attempt, []),
            knowledge_count=knowledge_counts.get(attempt, 0),
            next_attempt=(
                attempts[index + 1] if index + 1 < len(attempts) else None
            ),
        )
        for index, attempt in enumerate(attempts)
    ]

    all_step_pairs = [pair for pairs in step_pairs.values() for pair in pairs]
    all_tool_pairs = [pair for pairs in tool_pairs.values() for pair in pairs]
    all_knowledge_pairs = [
        pair for pairs in knowledge_pairs.values() for pair in pairs
    ]
    all_tool_ids = {
        (attempt, tool_id)
        for attempt, ids in tool_ids.items()
        for tool_id in ids
    }

    return TraceOverview(
        run=run_info(run),
        attempts=summaries,
        totals=TraceTotals(
            run_duration=_window(run.started_at, run.finished_at),
            tokens=_token_usage(calls),
            steps=len(step_rows),
            step_duration=_aggregate(all_step_pairs),
            model_calls=len(calls),
            model_duration=_aggregate(_model_pairs(calls)),
            tool_calls=len(all_tool_ids),
            tool_duration=_aggregate(all_tool_pairs),
            knowledge_searches=len(knowledge_rows),
            knowledge_duration=_aggregate(all_knowledge_pairs),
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
    """给出 Tool 调用状态与业务 success。

    RunEvent 终态事件优先；只有缺少关联终态事件时才降级使用 ToolExecution：

    | ToolExecution | output.success | 结果           |
    |---------------|----------------|----------------|
    | SUCCEEDED     | true           | succeeded      |
    | SUCCEEDED     | false          | business_failed|
    | SUCCEEDED     | 缺失/非法       | unknown_result |
    | FAILED        | 任意           | failed         |
    | RUNNING       | 任意           | running        |
    """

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
            output = execution.output_snapshot
            success = output.get("success") if isinstance(output, dict) else None
            if success is True:
                return "succeeded", True
            if success is False:
                return "business_failed", False
            return "unknown_result", None
        if execution.status == ToolExecutionStatus.FAILED:
            return "failed", None
        if execution.status == ToolExecutionStatus.RUNNING:
            return "running", None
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
    # 工具失败信息同样可能夹带用户输入，统一脱敏与截断。
    error_sanitized = sanitize_text(
        end_event.error if end_event is not None else None
    )
    redacted = (
        (input_sanitized.redacted_fields if input_sanitized else 0)
        + (output_sanitized.redacted_fields if output_sanitized else 0)
        + error_sanitized.redacted_fields
    )
    hidden = (input_sanitized.hidden_fields if input_sanitized else 0) + (
        output_sanitized.hidden_fields if output_sanitized else 0
    )
    truncated = bool(
        (input_sanitized and input_sanitized.truncated)
        or (output_sanitized and output_sanitized.truncated)
        or error_sanitized.truncated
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
        hidden_fields=hidden,
        truncated=truncated,
        error_type=end_event.error_type if end_event is not None else None,
        error=error_sanitized.preview,
        seq_started=start_event.seq if start_event is not None else None,
        seq_finished=end_event.seq if end_event is not None else None,
    )


async def list_tool_calls(
    db: AsyncSession, run: AgentRun, attempt: int, page: int, page_size: int
) -> ToolCallPage:
    """返回一次 Attempt 的 Tool 调用详情（含脱敏快照与真实耗时）。

    分页在数据库层完成：
    1. 先按 tool_id 聚合出该 Attempt 的工具调用顺序与总数；
    2. 只取当前页 tool_id 对应的事件与执行记录；
    3. tool_id 为空的执行记录（事件流登记超时）单独分页追加。

    这样无需先加载整条 Run 的事件或全部 ToolExecution，也不产生 N+1。
    """

    validate_attempt(run, attempt)
    tool_filter = (
        RunEvent.run_id == run.id,
        RunEvent.attempt == attempt,
        RunEvent.tool_id.is_not(None),
    )
    tool_total = await db.scalar(
        select(func.count(func.distinct(RunEvent.tool_id))).where(*tool_filter)
    ) or 0
    loose_filter = (
        ToolExecution.run_id == run.id,
        ToolExecution.attempt == attempt,
        ToolExecution.tool_id.is_(None),
    )
    loose_total = await db.scalar(
        select(func.count()).select_from(ToolExecution).where(*loose_filter)
    ) or 0
    total = tool_total + loose_total

    offset = (page - 1) * page_size
    ordered_ids: list[UUID] = []
    if offset < tool_total:
        rows = (
            await db.execute(
                select(RunEvent.tool_id)
                .where(*tool_filter)
                .group_by(RunEvent.tool_id)
                .order_by(func.min(RunEvent.seq), RunEvent.tool_id)
                .offset(offset)
                .limit(min(page_size, tool_total - offset))
            )
        ).scalars().all()
        ordered_ids = [tool_id for tool_id in rows if tool_id is not None]

    events: list[RunEvent] = []
    executions_by_tool: dict[UUID, ToolExecution] = {}
    if ordered_ids:
        events = list(
            await db.scalars(
                select(RunEvent)
                .where(
                    RunEvent.run_id == run.id,
                    RunEvent.attempt == attempt,
                    RunEvent.tool_id.in_(ordered_ids),
                )
                .order_by(RunEvent.seq)
            )
        )
        executions = await db.scalars(
            select(ToolExecution).where(
                ToolExecution.run_id == run.id,
                ToolExecution.attempt == attempt,
                ToolExecution.tool_id.in_(ordered_ids),
            )
        )
        executions_by_tool = {
            execution.tool_id: execution
            for execution in executions
            if execution.tool_id is not None
        }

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

    details: list[ToolCallDetail] = [
        _tool_call_detail(
            tool_id,
            executions_by_tool.get(tool_id),
            starts.get(tool_id),
            ends.get(tool_id),
            names.get(tool_id)
            or (
                executions_by_tool[tool_id].tool_name
                if tool_id in executions_by_tool
                else "unknown"
            ),
        )
        for tool_id in ordered_ids
    ]

    # 没有关联到 tool_id 的执行记录仍然展示（明确标注快照与事件不可关联）。
    loose_limit = page_size - len(ordered_ids)
    if loose_limit > 0 and offset + len(ordered_ids) >= tool_total:
        loose_executions = await db.scalars(
            select(ToolExecution)
            .where(*loose_filter)
            .order_by(ToolExecution.started_at.asc(), ToolExecution.id.asc())
            .offset(max(0, offset - tool_total))
            .limit(loose_limit)
        )
        details.extend(
            _tool_call_detail(None, execution, None, None, execution.tool_name)
            for execution in loose_executions
        )

    return ToolCallPage(
        items=details, total=total, page=page, page_size=page_size
    )


async def get_knowledge_trace(
    db: AsyncSession,
    run: AgentRun,
    user_id: UUID,
    attempt: int,
) -> KnowledgeTrace:
    """返回一次 Attempt 的知识检索记录与当前仍可访问的引用。"""

    validate_attempt(run, attempt)
    # 直接在数据库按 run_id + attempt 过滤，只读取知识检索事件。
    events = list(
        await db.scalars(
            select(RunEvent)
            .where(
                RunEvent.run_id == run.id,
                RunEvent.attempt == attempt,
                RunEvent.knowledge_search_id.is_not(None),
            )
            .order_by(RunEvent.seq)
        )
    )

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
        # 检索失败原因来自外部检索组件，同样按自由文本脱敏后展示。
        search_error = sanitize_text(
            end_event.error if end_event is not None else None
        )
        searches.append(
            KnowledgeSearchDetail(
                knowledge_search_id=search_id,
                status=status,
                started_at=start,
                finished_at=end,
                duration=_window(start, end),
                hit_count=end_event.hit_count if end_event is not None else None,
                error=search_error.preview,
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
        # 文档标题与引用片段都来自知识文档正文，属于自由文本：展示前统一脱敏并
        # 限制长度；无权访问时保持 None，不返回任何文档内容。
        document_title = (
            sanitize_text(item.get("document_title"), FieldPolicy.LABEL)
            if accessible
            else None
        )
        section_title = (
            sanitize_text(item.get("section_title"), FieldPolicy.LABEL)
            if accessible
            else None
        )
        excerpt = sanitize_text(item.get("excerpt")) if accessible else None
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
                    document_title.preview if document_title else None
                ),
                page_number=item.get("page_number") if accessible else None,
                section_title=(
                    section_title.preview if section_title else None
                ),
                excerpt=excerpt.preview if excerpt else None,
            )
        )
    return traces


def _approval_detail(approval: Approval) -> RunApprovalDetail:
    """审批详情：自由文本与参数快照统一走安全摘要。

    标题、描述、拒绝原因都可能包含用户提供的自由文本，不能无条件返回：
    统一做 PII 脱敏与长度上限，并把脱敏/隐藏/截断状态透传给前端。
    审批状态与业务数据本身不做任何修改。
    """

    title = sanitize_text(approval.title, FieldPolicy.LABEL)
    description = sanitize_text(approval.description)
    rejection_reason = sanitize_text(approval.rejection_reason)
    payload = sanitize_arguments(approval.payload_snapshot)

    return RunApprovalDetail(
        approval_id=approval.id,
        attempt=approval.attempt,
        tool_name=approval.tool_name,
        tool_call_id=approval.tool_call_id,
        approval_type=approval.approval_type,
        title=title.preview or "",
        description=description.preview,
        status=approval.status,
        decision=approval.decision,
        requested_by=approval.requested_by,
        decided_by=approval.decided_by,
        rejection_reason=rejection_reason.preview,
        created_at=approval.created_at,
        expires_at=approval.expires_at,
        decided_at=approval.decided_at,
        payload_summary=payload.preview,
        redacted_fields=(
            payload.redacted_fields
            + title.redacted_fields
            + description.redacted_fields
            + rejection_reason.redacted_fields
        ),
        hidden_fields=payload.hidden_fields,
        truncated=(
            payload.truncated
            or title.truncated
            or description.truncated
            or rejection_reason.truncated
        ),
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
