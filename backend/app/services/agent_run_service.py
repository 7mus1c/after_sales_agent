"""维护数据库里的 Run 记录。API 提交和查询，Worker 领取并写回执行结果。"""

from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run import AgentRun, AgentRunStatus
from app.services.run_event_service import record_status_event

RUN_PERMISSION = "ticket:read"
MAX_ATTEMPTS = 3
TIMEOUT_ERROR = "Agent Run 执行超时。"


class RunConflict(ValueError):
    """Run 当前状态或提交参数与操作冲突。"""


async def enqueue_run(
    db: AsyncSession,
    tenant_id: UUID,
    user_id: UUID,
    message: str,
    idempotency_key: str | None,
) -> AgentRun:
    """把消息保存为待执行的 Run，提交事务后返回记录。

    同一发起人用相同幂等键重发相同消息时返回原记录。
    如果这个键对应另一条消息，则抛出 RunConflict，由 API 返回 409。
    """

    statement = insert(AgentRun).values(
        tenant_id=tenant_id,
        user_id=user_id,
        message=message,
        idempotency_key=idempotency_key,
    )
    if idempotency_key is not None:
        # 用数据库唯一约束处理并发提交。两个请求同时插入时，也只会创建一条 Run。
        statement = statement.on_conflict_do_nothing(
            constraint="uq_agent_runs_idempotency_key"
        )

    # .returning(AgentRun) 让数据库在插入成功后，顺便把整条新记录返回来。
    # db.scalar(...) 异步执行这条语句，并直接取出返回的那一个 AgentRun 实例。
    run = await db.scalar(statement.returning(AgentRun))
    if run is None:
        # 幂等命中旧记录：没有发生状态变化，不追加新的 queued 事件。
        run = (
            await db.scalars(
                select(AgentRun).where(
                    AgentRun.tenant_id == tenant_id,
                    AgentRun.user_id == user_id,
                    AgentRun.idempotency_key == idempotency_key,
                )
            )
        ).one()
        if run.message != message:
            raise RunConflict("该幂等键已用于另一条消息。")
    else:
        # 新插入的行由本次事务持锁，事件和 Run 一起提交。
        await record_status_event(
            db, run.id, status=AgentRunStatus.QUEUED, attempt=run.attempt
        )

    # 提交后，Worker 才能用自己的数据库会话读到新 Run。
    await db.commit()
    return run


def _owned_runs(tenant_id: UUID, user_id: UUID):
    """构造按租户和发起人限定范围的查询，供用户侧的读取和更新复用。"""

    return select(AgentRun).where(
        AgentRun.tenant_id == tenant_id, AgentRun.user_id == user_id
    )


async def get_run(
    db: AsyncSession, tenant_id: UUID, user_id: UUID, run_id: UUID
) -> AgentRun | None:
    """按编号查找本人发起的 Run。查询范围内没有这条记录时返回 None。"""

    return await db.scalar(_owned_runs(tenant_id, user_id).where(AgentRun.id == run_id))


async def list_runs(
    db: AsyncSession, tenant_id: UUID, user_id: UUID, page: int, page_size: int
) -> list[AgentRun]:
    """按创建时间倒序分页列出本人发起的 Run，页码从 1 开始。"""

    runs = await db.scalars(
        _owned_runs(tenant_id, user_id)
        .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(runs)


async def cancel_run(
    db: AsyncSession, tenant_id: UUID, user_id: UUID, run_id: UUID
) -> AgentRun | None:
    """取消排队中或执行中的 Run，重复取消时返回已有记录。

    返回 None 表示当前用户查不到这条 Run。已完成或失败时抛出 RunConflict。
    """

    # 锁住目标行，保证检查状态到提交取消之间，Worker 无法同时写入完成状态。
    run = await db.scalar(
        _owned_runs(tenant_id, user_id).where(AgentRun.id == run_id).with_for_update()
    )
    if run is None or run.status == AgentRunStatus.CANCELLED:
        return run
    if run.status not in (AgentRunStatus.QUEUED, AgentRunStatus.RUNNING):
        raise RunConflict("只有排队中或执行中的 Run 可以取消。")

    # 记录取消时间，更新状态为已取消。
    # 并清除截止时间，因为取消后没有截止时间了。
    finished_at = await db.scalar(select(func.clock_timestamp()))
    run.status = AgentRunStatus.CANCELLED
    run.finished_at = finished_at
    run.deadline_at = None
    await record_status_event(
        db, run.id, status=AgentRunStatus.CANCELLED, attempt=run.attempt
    )
    await db.commit()
    return run


async def retry_run(
    db: AsyncSession, tenant_id: UUID, user_id: UUID, run_id: UUID, attempt: int
) -> AgentRun | None:
    """将指定的失败尝试退回队列，沿用原 Run ID。

    attempt 是客户端从详情里读到的失败尝试编号。只有当前失败尝试匹配且
    未达到次数上限时才重新排队。下一次领取时由 Worker 增加编号。
    """

    run = await db.scalar(
        _owned_runs(tenant_id, user_id).where(AgentRun.id == run_id).with_for_update()
    )
    if run is None:
        return None
    if run.status != AgentRunStatus.FAILED or run.attempt != attempt:
        raise RunConflict("只能重试当前失败的尝试。")
    if run.attempt >= MAX_ATTEMPTS:
        raise RunConflict("该 Run 已达到尝试次数上限。")

    run.status = AgentRunStatus.QUEUED
    run.started_at = None
    run.finished_at = None
    run.error = None
    # 沿用失败尝试号；Worker 下次领取时才递增。旧 failed 事件保持不变。
    await record_status_event(
        db, run.id, status=AgentRunStatus.QUEUED, attempt=run.attempt
    )
    await db.commit()
    return run


async def claim_next_run(db: AsyncSession, timeout_seconds: int) -> AgentRun | None:
    """领取最早的一条可用 Run，记录开始时间、截止时间和尝试编号。

    没有可领取的任务时返回 None。调用方提交领取事务后再执行 Agent。
    """

    queued_run = (
        select(AgentRun.id)
        .where(AgentRun.status == AgentRunStatus.QUEUED)
        .order_by(AgentRun.created_at, AgentRun.id)
        .limit(1)
        # 遇到另一个 Worker 正在领取的行就跳过，继续找下一条待执行任务。
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    run = await db.scalar(
        update(AgentRun)
        .where(AgentRun.id == queued_run)
        .values(
            status=AgentRunStatus.RUNNING,
            attempt=AgentRun.attempt + 1,
            started_at=func.clock_timestamp(),
            deadline_at=func.clock_timestamp() + timedelta(seconds=timeout_seconds),
        )
        .returning(AgentRun)
    )
    if run is not None:
        # RETURNING 拿到的是递增后的 attempt；UPDATE 已锁住该行，取号安全。
        await record_status_event(
            db, run.id, status=AgentRunStatus.RUNNING, attempt=run.attempt
        )
    return run


def _running_attempt(run: AgentRun):
    """构造当前执行尝试的匹配条件，防止旧 Worker 写回已经重试的 Run。"""

    return (
        AgentRun.id == run.id,
        AgentRun.status == AgentRunStatus.RUNNING,
        AgentRun.attempt == run.attempt,
    )


async def is_running(db: AsyncSession, run: AgentRun) -> bool:
    """读取数据库中的最新状态，确认这一次尝试仍在执行。"""

    return (
        await db.scalar(select(AgentRun.id).where(*_running_attempt(run))) is not None
    )


async def complete_run(
    db: AsyncSession, run: AgentRun, *, result: str, ticket_id: UUID | None
) -> bool:
    """写入成功结果并返回是否更新到目标行，事务由调用方提交。

    只有同一个尝试仍在执行且未超时时才能完成。调用方可以在同一事务里
    提交工单写入与 Run 结果。返回 False 时，调用方应回滚本次工单写入。
    """

    completed_id = await db.scalar(
        update(AgentRun)
        .where(*_running_attempt(run), AgentRun.deadline_at > func.clock_timestamp())
        .values(
            status=AgentRunStatus.COMPLETED,
            result=result,
            ticket_id=ticket_id,
            finished_at=func.clock_timestamp(),
            deadline_at=None,
        )
        .returning(AgentRun.id)
    )
    if completed_id is not None:
        # 状态确实变成了 completed，才留下这条事件。它和结果在同一个事务里。
        await record_status_event(
            db, run.id, status=AgentRunStatus.COMPLETED, attempt=run.attempt
        )
    return completed_id is not None


def _failed_values(error: str) -> dict:
    """生成失败终态所需字段，供执行异常和超时扫描共用。"""

    return {
        "status": AgentRunStatus.FAILED,
        "error": error,
        "finished_at": func.clock_timestamp(),
        "deadline_at": None,
    }


async def fail_run(db: AsyncSession, run: AgentRun, error: str) -> bool:
    """记录当前尝试的失败原因，返回是否更新成功，由调用方提交事务。"""

    failed_id = await db.scalar(
        update(AgentRun)
        .where(*_running_attempt(run))
        .values(**_failed_values(error))
        .returning(AgentRun.id)
    )
    if failed_id is not None:
        # 失败原因写进事件后，不会被之后的重试清空，事后仍能查到。
        await record_status_event(
            db, run.id, status=AgentRunStatus.FAILED, attempt=run.attempt, error=error
        )
    return failed_id is not None


async def expire_runs(db: AsyncSession) -> None:
    """将超过截止时间的运行记录标记为失败，由调用方提交事务。

    Worker 进程中途退出时，后续 Worker 用这次扫描收尾。逐条处理是为了给每条
    Run 留下自己的失败事件；SKIP LOCKED 让多个 Worker 分工，避免重复扫描。
    """

    expired = (
        await db.execute(
            select(AgentRun.id, AgentRun.attempt)
            .where(
                AgentRun.status == AgentRunStatus.RUNNING,
                AgentRun.deadline_at <= func.statement_timestamp(),
            )
            .with_for_update(skip_locked=True)
        )
    ).all()
    for run_id, attempt in expired:
        # 行已被上面的 SELECT FOR UPDATE 锁住，RETURNING 再确认一次更新生效。
        updated_id = await db.scalar(
            update(AgentRun)
            .where(AgentRun.id == run_id)
            .values(**_failed_values(TIMEOUT_ERROR))
            .returning(AgentRun.id)
        )
        if updated_id is not None:
            await record_status_event(
                db,
                run_id,
                status=AgentRunStatus.FAILED,
                attempt=attempt,
                error=TIMEOUT_ERROR,
            )
