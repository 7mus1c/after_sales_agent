"""维护 Run 的事件流。状态每变更一次就追加一行，供历史查询和 SSE 订阅读取。

10.3 起扩展 Step 事件：record_event() 是统一写入入口，
record_status_event() 保持原有签名与语义，record_step_event() 在
AgentRun 行锁与状态/attempt 守卫下写入 Step 事件。
10.4 起扩展 Tool 事件：record_tool_event() 使用同一序列与同一守卫。
"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.run_event import RunEvent, RunEventType

_STEP_EVENT_TYPES = frozenset({
    RunEventType.STEP_STARTED,
    RunEventType.STEP_COMPLETED,
    RunEventType.STEP_FAILED,
})

_TOOL_EVENT_TYPES = frozenset({
    RunEventType.TOOL_STARTED,
    RunEventType.TOOL_COMPLETED,
    RunEventType.TOOL_FAILED,
})

_APPROVAL_EVENT_TYPES = frozenset({
    RunEventType.APPROVAL_REQUESTED,
    RunEventType.APPROVAL_RESOLVED,
    RunEventType.APPROVAL_EXPIRED,
    RunEventType.APPROVAL_CANCELLED,
})

_KNOWLEDGE_EVENT_TYPES = frozenset({
    RunEventType.KNOWLEDGE_SEARCH_STARTED,
    RunEventType.KNOWLEDGE_SEARCH_COMPLETED,
    RunEventType.KNOWLEDGE_SEARCH_FAILED,
})

# Step / Tool 事件在正常执行（RUNNING）、崩溃恢复（RECOVERING）和
# 审批恢复（WAITING_APPROVAL）期间都允许写入。
EXECUTING_STATUSES = frozenset({
    AgentRunStatus.RUNNING,
    AgentRunStatus.RECOVERING,
    AgentRunStatus.WAITING_APPROVAL,
})


def tool_event_key(
    run_id: UUID, attempt: int, tool_id: UUID, event_type: RunEventType
) -> str:
    """Tool 生命周期事件的稳定逻辑键。

    事件流消费方、工具事务与子 Agent 内的 MCP 工具都使用同一个键；
    重复投递或重复写入只会产生一条 RunEvent。
    """

    return f"tool:{run_id}:{attempt}:{tool_id}:{event_type.value}"


def _validate_event_structure(
    event_type: RunEventType,
    status: AgentRunStatus | None,
    step_id: UUID | None,
    step_name: str | None,
    tool_id: UUID | None = None,
    tool_name: str | None = None,
    success: bool | None = None,
    error_type: str | None = None,
    error: str | None = None,
    approval_id: UUID | None = None,
    knowledge_search_id: UUID | None = None,
    hit_count: int | None = None,
) -> None:
    """Python 层事件结构校验；数据库 CHECK 约束是第二层保护。"""

    # success 只允许 True/False/None。bool 是 int 的子类，必须用 type() 精确判断，
    # 否则 1/0 会被当作布尔值写入，非法类型也不能在 Python 层及时暴露。
    if success is not None and type(success) is not bool:
        raise ValueError("success 只允许 True/False/None。")
    if hit_count is not None and (type(hit_count) is not int or hit_count < 0):
        raise ValueError("hit_count 只允许非负整数。")

    if event_type == RunEventType.STATUS_CHANGED:
        if status is None:
            raise ValueError("status_changed 事件必须携带 status。")
        if step_id is not None or step_name is not None:
            raise ValueError("status_changed 事件不能携带 step_id/step_name。")
        if tool_id is not None or tool_name is not None:
            raise ValueError("status_changed 事件不能携带 tool_id/tool_name。")
        if success is not None or error_type is not None:
            raise ValueError("status_changed 事件不能携带 success/error_type。")
        if approval_id is not None:
            raise ValueError("status_changed 事件不能携带 approval_id。")
        if knowledge_search_id is not None or hit_count is not None:
            raise ValueError("status_changed 事件不能携带知识检索字段。")
        return

    if event_type in _STEP_EVENT_TYPES:
        if status is not None:
            raise ValueError("Step 事件不能携带 status。")
        if step_id is None or not step_name:
            raise ValueError("Step 事件必须携带 step_id 和 step_name。")
        if tool_id is not None or tool_name is not None:
            raise ValueError("Step 事件不能携带 tool_id/tool_name。")
        if success is not None or error_type is not None:
            raise ValueError("Step 事件不能携带 success/error_type。")
        if approval_id is not None:
            raise ValueError("Step 事件不能携带 approval_id。")
        if knowledge_search_id is not None or hit_count is not None:
            raise ValueError("Step 事件不能携带知识检索字段。")
        return

    if event_type in _TOOL_EVENT_TYPES:
        if status is not None:
            raise ValueError("Tool 事件不能携带 status。")
        if step_id is not None or step_name is not None:
            raise ValueError("Tool 事件不能携带 step_id/step_name。")
        if tool_id is None or not tool_name:
            raise ValueError("Tool 事件必须携带 tool_id 和 tool_name。")
        if approval_id is not None:
            raise ValueError("Tool 事件不能携带 approval_id。")
        if knowledge_search_id is not None or hit_count is not None:
            raise ValueError("Tool 事件不能携带知识检索字段。")
        if event_type == RunEventType.TOOL_STARTED:
            if success is not None or error_type is not None or error is not None:
                raise ValueError("tool_started 事件不能携带 success/error_type/error。")
            return
        if event_type == RunEventType.TOOL_COMPLETED:
            if error_type is not None or error is not None:
                raise ValueError("tool_completed 事件不能携带 error_type/error。")
            return
        # tool_failed：success 必须为空，error_type/error 可选。
        if success is not None:
            raise ValueError("tool_failed 事件不能携带 success。")
        return

    if event_type in _APPROVAL_EVENT_TYPES:
        if approval_id is None:
            raise ValueError("审批事件必须携带 approval_id。")
        if status is not None:
            raise ValueError("审批事件不能携带 status。")
        if step_id is not None or step_name is not None:
            raise ValueError("审批事件不能携带 step_id/step_name。")
        if tool_id is not None or tool_name is not None:
            raise ValueError("审批事件不能携带 tool_id/tool_name。")
        if success is not None or error_type is not None or error is not None:
            raise ValueError("审批事件不能携带 success/error_type/error。")
        if knowledge_search_id is not None or hit_count is not None:
            raise ValueError("审批事件不能携带知识检索字段。")
        return

    if event_type in _KNOWLEDGE_EVENT_TYPES:
        if knowledge_search_id is None:
            raise ValueError("知识检索事件必须携带 knowledge_search_id。")
        # 知识事件不与状态、Step、Tool、审批字段混用。
        if status is not None or step_id is not None or step_name is not None:
            raise ValueError("知识检索事件不能携带状态/Step 字段。")
        if tool_id is not None or tool_name is not None:
            raise ValueError("知识检索事件不能携带 Tool 字段。")
        if success is not None or error_type is not None or approval_id is not None:
            raise ValueError("知识检索事件不能携带 success/error_type/approval_id。")
        if event_type == RunEventType.KNOWLEDGE_SEARCH_STARTED:
            if error is not None or hit_count is not None:
                raise ValueError("knowledge_search_started 不能携带 error/hit_count。")
            return
        if event_type == RunEventType.KNOWLEDGE_SEARCH_COMPLETED:
            if hit_count is None:
                raise ValueError("knowledge_search_completed 必须携带 hit_count。")
            if error is not None:
                raise ValueError("knowledge_search_completed 不能携带 error。")
            return
        # KNOWLEDGE_SEARCH_FAILED：只允许安全错误摘要。
        if hit_count is not None:
            raise ValueError("knowledge_search_failed 不能携带 hit_count。")
        if not error:
            raise ValueError("knowledge_search_failed 必须携带安全 error。")
        return

    raise ValueError(f"未知的事件类型：{event_type}")


async def record_event(
    db: AsyncSession,
    run_id: UUID,
    *,
    event_type: RunEventType,
    attempt: int,
    error: str | None = None,
    status: AgentRunStatus | None = None,
    step_id: UUID | None = None,
    step_name: str | None = None,
    tool_id: UUID | None = None,
    tool_name: str | None = None,
    success: bool | None = None,
    error_type: str | None = None,
    approval_id: UUID | None = None,
    knowledge_search_id: UUID | None = None,
    hit_count: int | None = None,
) -> RunEvent:
    """统一事件写入入口。

    序号在每个 Run 内从 1 递增。调用方必须先用 UPDATE 或 FOR UPDATE 锁住
    AgentRun 父行并持有到提交：同一条 Run 的写入因此排队取号，不会重号。
    Python 层先做事件结构校验（数据库 CHECK 约束是第二层保护）；
    只 flush 不 commit，事务由调用方控制。
    """

    _validate_event_structure(
        event_type,
        status,
        step_id,
        step_name,
        tool_id,
        tool_name,
        success,
        error_type,
        error,
        approval_id,
        knowledge_search_id,
        hit_count,
    )

    last_seq = await db.scalar(
        select(func.max(RunEvent.seq)).where(RunEvent.run_id == run_id)
    )
    event = RunEvent(
        run_id=run_id,
        seq=(last_seq or 0) + 1,
        event_type=event_type,
        status=status,
        attempt=attempt,
        error=error,
        step_id=step_id,
        step_name=step_name,
        tool_id=tool_id,
        tool_name=tool_name,
        success=success,
        error_type=error_type,
        approval_id=approval_id,
        knowledge_search_id=knowledge_search_id,
        hit_count=hit_count,
    )
    db.add(event)
    # 立即执行 INSERT 但不提交：约束错误在这里暴露，事件与业务变更同进同退。
    await db.flush()
    return event


async def record_status_event(
    db: AsyncSession,
    run_id: UUID,
    *,
    status: AgentRunStatus,
    attempt: int,
    error: str | None = None,
) -> RunEvent:
    """为一次已经生效的状态变更追加一条事件，事务由调用方提交。

    保持原有签名与调用语义，内部统一走 record_event()。
    序号分配仍然要求调用方持有对应 AgentRun 行锁。
    """

    return await record_event(
        db,
        run_id,
        event_type=RunEventType.STATUS_CHANGED,
        attempt=attempt,
        error=error,
        status=status,
    )


async def _lock_writable_run(
    db: AsyncSession,
    run_id: UUID,
    attempt: int,
    allowed_statuses: frozenset[str] = frozenset({AgentRunStatus.RUNNING}),
    execution_token: int | None = None,
):
    """锁住 AgentRun 父行并校验本次写入是否仍然有效。

    锁顺序：先对 AgentRun 执行 SELECT FOR UPDATE（与取消、重试的写回
    串行化），再校验 Run 状态与 attempt。

    查询必须带 populate_existing=True：Session 身份映射里可能残留本事务
    早先加载的旧 AgentRun 对象（例如 Run 随后被其他会话取消并提交），
    普通查询不会刷新它，会读到过期的 RUNNING 状态导致过期写入。
    一次 FOR UPDATE 查询同时完成加锁与强制刷新。

    - Run 不存在、不在 allowed_statuses 中（已取消/已完成等）→ 返回 None；
    - attempt 与 Run 当前尝试不匹配（旧 Worker 的过期写入）→ 返回 None；
    - execution_token 与 Run 当前执行权令牌不匹配（已被接管）→ 返回 None；
    - 校验通过时返回已加锁的 Run。
    """

    run = await db.scalar(
        select(AgentRun)
        .where(AgentRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        return None
    if run.status not in allowed_statuses:
        return None
    if run.attempt != attempt:
        return None
    if execution_token is not None and run.execution_token != execution_token:
        return None
    return run


async def lock_writable_run(
    db, run_id, attempt, execution_token: int | None = None
):
    """业务事务内写事件前先锁定 AgentRun，统一锁顺序避免并发死锁。

    有副作用工具的事务会先拿 AgentRun 行锁，再锁 ToolExecution / 业务行；
    事件流的独立事件事务同样只锁 AgentRun，因此不会形成环。
    execution_token 非空时同时校验执行权，旧 Worker 再也无法写事件。
    """

    return await _lock_writable_run(
        db, run_id, attempt, EXECUTING_STATUSES, execution_token
    )


async def record_step_event(
    db: AsyncSession,
    run_id: UUID,
    *,
    event_type: RunEventType,
    attempt: int,
    step_id: UUID,
    step_name: str,
    error: str | None = None,
    execution_token: int | None = None,
) -> RunEvent | None:
    """写入一次节点执行的 Step 事件，事务由调用方控制，不 commit。

    守卫语义见 _lock_writable_run()：无法写入时返回 None，
    attempt 使用执行开始时的快照，避免旧执行把事件写成新尝试。
    """

    if event_type not in _STEP_EVENT_TYPES:
        raise ValueError(
            f"record_step_event 只允许 STEP_STARTED/STEP_COMPLETED/STEP_FAILED，"
            f"收到：{event_type}"
        )

    if (
        await _lock_writable_run(
            db, run_id, attempt, EXECUTING_STATUSES, execution_token
        )
        is None
    ):
        return None

    return await record_event(
        db,
        run_id,
        event_type=event_type,
        attempt=attempt,
        error=error,
        step_id=step_id,
        step_name=step_name,
    )


async def record_tool_event(
    db: AsyncSession,
    run_id: UUID,
    *,
    event_type: RunEventType,
    attempt: int,
    tool_id: UUID,
    tool_name: str,
    success: bool | None = None,
    error_type: str | None = None,
    error: str | None = None,
    execution_token: int | None = None,
) -> RunEvent | None:
    """写入一次工具调用的 Tool 事件，事务由调用方控制，不 commit。

    与 record_step_event 共用同一行锁、状态守卫、attempt 守卫和
    seq 生成逻辑，因此 Tool 事件与状态/Step 事件在同一条序列上递增。
    """

    if event_type not in _TOOL_EVENT_TYPES:
        raise ValueError(
            f"record_tool_event 只允许 TOOL_STARTED/TOOL_COMPLETED/TOOL_FAILED，"
            f"收到：{event_type}"
        )

    if (
        await _lock_writable_run(
            db, run_id, attempt, EXECUTING_STATUSES, execution_token
        )
        is None
    ):
        return None

    return await record_event(
        db,
        run_id,
        event_type=event_type,
        attempt=attempt,
        error=error,
        tool_id=tool_id,
        tool_name=tool_name,
        success=success,
        error_type=error_type,
    )


async def record_approval_event(
    db: AsyncSession,
    run_id: UUID,
    *,
    event_type: RunEventType,
    attempt: int,
    approval_id: UUID,
    execution_token: int | None = None,
) -> RunEvent | None:
    """写入一条审批事件，事务由调用方控制，不 commit。

    审批事件在 RUNNING（申请）或 WAITING_APPROVAL（决策/过期/撤销）期间写入；
    同样先锁 AgentRun 父行，保证与状态变更、Step/Tool 事件共用一条 seq 序列。
    """

    if event_type not in _APPROVAL_EVENT_TYPES:
        raise ValueError(
            "record_approval_event 只允许 APPROVAL_* 事件，"
            f"收到：{event_type}"
        )

    if (
        await _lock_writable_run(
            db, run_id, attempt, EXECUTING_STATUSES, execution_token
        )
        is None
    ):
        return None

    return await record_event(
        db,
        run_id,
        event_type=event_type,
        attempt=attempt,
        approval_id=approval_id,
    )


async def record_knowledge_event(
    db: AsyncSession,
    run_id: UUID,
    *,
    event_type: RunEventType,
    attempt: int,
    knowledge_search_id: UUID,
    hit_count: int | None = None,
    error: str | None = None,
    execution_token: int | None = None,
) -> RunEvent | None:
    """写入一条知识检索事件，事务由调用方控制。

    与 Step/Tool/审批事件共用同一行锁与 seq 序列；失败时只保存安全的
    错误摘要（调用方负责裁剪），不会把检索原文或异常堆栈写入事件表。
    """

    if event_type not in _KNOWLEDGE_EVENT_TYPES:
        raise ValueError(
            "record_knowledge_event 只允许 KNOWLEDGE_SEARCH_* 事件，"
            f"收到：{event_type}"
        )

    if (
        await _lock_writable_run(
            db, run_id, attempt, EXECUTING_STATUSES, execution_token
        )
        is None
    ):
        return None

    return await record_event(
        db,
        run_id,
        event_type=event_type,
        attempt=attempt,
        error=error,
        knowledge_search_id=knowledge_search_id,
        hit_count=hit_count,
    )


async def list_run_events(
    db: AsyncSession, run_id: UUID, after_seq: int = 0, limit: int | None = None
) -> list[RunEvent]:
    """按序号升序返回一条 Run 的事件，after_seq 指定从第几条之后开始取。

    limit 可选，供 SSE 逐批补齐历史事件时限制单批大小；不传时行为不变。
    """

    statement = (
        select(RunEvent)
        .where(RunEvent.run_id == run_id, RunEvent.seq > after_seq)
        .order_by(RunEvent.seq)
    )
    if limit is not None:
        statement = statement.limit(limit)
    events = await db.scalars(statement)
    return list(events)


async def record_logical_event(
    db: AsyncSession,
    run_id: UUID,
    *,
    event_type: RunEventType,
    attempt: int,
    logical_event_key: str,
    error: str | None = None,
    status: AgentRunStatus | None = None,
    step_id: UUID | None = None,
    step_name: str | None = None,
    tool_id: UUID | None = None,
    tool_name: str | None = None,
    success: bool | None = None,
    error_type: str | None = None,
    approval_id: UUID | None = None,
    knowledge_search_id: UUID | None = None,
    hit_count: int | None = None,
    execution_token: int | None = None,
) -> RunEvent | None:
    """写入一条带逻辑身份的事件；重复投递命中唯一约束时直接忽略。

    Outbox 投递使用该入口：同一条逻辑事件无论投递多少次，都只会分配一次 seq，
    SSE 的 after_seq 与 Last-Event-ID 语义因此保持不变。
    """

    _validate_event_structure(
        event_type,
        status,
        step_id,
        step_name,
        tool_id,
        tool_name,
        success,
        error_type,
        error,
        approval_id,
        knowledge_search_id,
        hit_count,
    )

    if (
        await _lock_writable_run(
            db, run_id, attempt, EXECUTING_STATUSES, execution_token
        )
        is None
    ):
        return None

    last_seq = await db.scalar(
        select(func.max(RunEvent.seq)).where(RunEvent.run_id == run_id)
    )
    statement = (
        insert(RunEvent)
        .values(
            run_id=run_id,
            seq=(last_seq or 0) + 1,
            event_type=event_type,
            status=status,
            attempt=attempt,
            error=error,
            step_id=step_id,
            step_name=step_name,
            tool_id=tool_id,
            tool_name=tool_name,
            success=success,
            error_type=error_type,
            approval_id=approval_id,
            knowledge_search_id=knowledge_search_id,
            hit_count=hit_count,
            logical_event_key=logical_event_key,
        )
        .on_conflict_do_nothing(constraint="uq_run_events_run_logical_key")
        .returning(RunEvent)
    )
    return await db.scalar(statement)
