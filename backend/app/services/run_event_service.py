"""维护 Run 的事件流。状态每变更一次就追加一行，供历史查询和 SSE 订阅读取。

10.3 起扩展 Step 事件：record_event() 是统一写入入口，
record_status_event() 保持原有签名与语义，record_step_event() 在
AgentRun 行锁与状态/attempt 守卫下写入 Step 事件。
"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.run_event import RunEvent, RunEventType

_STEP_EVENT_TYPES = frozenset({
    RunEventType.STEP_STARTED,
    RunEventType.STEP_COMPLETED,
    RunEventType.STEP_FAILED,
})


def _validate_event_structure(
    event_type: RunEventType,
    status: AgentRunStatus | None,
    step_id: UUID | None,
    step_name: str | None,
) -> None:
    """Python 层事件结构校验；数据库 CHECK 约束是第二层保护。"""

    if event_type == RunEventType.STATUS_CHANGED:
        if status is None:
            raise ValueError("status_changed 事件必须携带 status。")
        if step_id is not None or step_name is not None:
            raise ValueError("status_changed 事件不能携带 step_id/step_name。")
        return

    if event_type not in _STEP_EVENT_TYPES:
        raise ValueError(f"未知的事件类型：{event_type}")
    if status is not None:
        raise ValueError("Step 事件不能携带 status。")
    if step_id is None or not step_name:
        raise ValueError("Step 事件必须携带 step_id 和 step_name。")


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
) -> RunEvent:
    """统一事件写入入口。

    序号在每个 Run 内从 1 递增。调用方必须先用 UPDATE 或 FOR UPDATE 锁住
    AgentRun 父行并持有到提交：同一条 Run 的写入因此排队取号，不会重号。
    Python 层先做事件结构校验（数据库 CHECK 约束是第二层保护）；
    只 flush 不 commit，事务由调用方控制。
    """

    _validate_event_structure(event_type, status, step_id, step_name)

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


async def record_step_event(
    db: AsyncSession,
    run_id: UUID,
    *,
    event_type: RunEventType,
    attempt: int,
    step_id: UUID,
    step_name: str,
    error: str | None = None,
) -> RunEvent | None:
    """写入一次节点执行的 Step 事件，事务由调用方控制，不 commit。

    锁顺序：先对 AgentRun 执行 SELECT FOR UPDATE（与取消、重试的写回
    串行化），再校验 Run 状态与 attempt。

    查询必须带 populate_existing=True：Session 身份映射里可能残留本事务
    早先加载的旧 AgentRun 对象（例如 Run 随后被其他会话取消并提交），
    普通查询不会刷新它，会读到过期的 RUNNING 状态导致过期写入。
    一次 FOR UPDATE 查询同时完成加锁与强制刷新。

    - Run 不存在或不在 RUNNING 状态（已取消/已完成等）→ 不写入，返回 None；
    - attempt 与 Run 当前尝试不匹配（旧 Worker 的过期写入）→ 不写入，返回 None；
    - 匹配时调用 record_event() 并返回创建的事件。
    """

    if event_type not in _STEP_EVENT_TYPES:
        raise ValueError(
            f"record_step_event 只允许 STEP_STARTED/STEP_COMPLETED/STEP_FAILED，"
            f"收到：{event_type}"
        )

    run = await db.scalar(
        select(AgentRun)
        .where(AgentRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        return None
    if run.status != AgentRunStatus.RUNNING:
        return None
    if run.attempt != attempt:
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
