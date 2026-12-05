"""维护 Run 的事件流。状态每变更一次就追加一行，供历史查询和 SSE 订阅读取。"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run import AgentRunStatus
from app.models.run_event import RunEvent, RunEventType


async def record_status_event(
    db: AsyncSession,
    run_id: UUID,
    *,
    status: AgentRunStatus,
    attempt: int,
    error: str | None = None,
) -> RunEvent:
    """为一次已经生效的状态变更追加一条事件，事务由调用方提交。

    序号在每个 Run 内从 1 递增。调用方必须先用 UPDATE 或 FOR UPDATE 锁住该
    Run 的行并持有到提交：同一条 Run 的写入因此排队取号，不会出现重号。
    """

    last_seq = await db.scalar(
        select(func.max(RunEvent.seq)).where(RunEvent.run_id == run_id)
    )
    event = RunEvent(
        run_id=run_id,
        seq=(last_seq or 0) + 1,
        event_type=RunEventType.STATUS_CHANGED,
        status=status,
        attempt=attempt,
        error=error,
    )
    db.add(event)
    # 立即执行 INSERT 但不提交：约束错误在这里暴露，事件仍与状态变更同进同退。
    await db.flush()
    return event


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
