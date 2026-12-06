"""审批决策后的恢复任务：认领、租约、fencing token 与收尾。

认领使用 PostgreSQL 的 FOR UPDATE SKIP LOCKED：多个 Worker 可以同时扫描，
每个任务只会落到一个 Worker 手里；租约过期后允许其他 Worker 重新认领，
每次认领递增 fencing_token，旧 Worker 的写回会被拒绝。
"""

from datetime import timedelta
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.recovery_task import RecoveryTask, RecoveryTaskStatus


class RecoveryTaskConflict(ValueError):
    """恢复任务当前状态不允许执行该操作。"""


async def enqueue_recovery_task(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    run_id: UUID,
    approval_id: UUID,
    attempt: int,
) -> RecoveryTask:
    """为已决策的审批创建恢复任务，事务由调用方控制。

    唯一约束保证同一个审批单只产生一条恢复任务；重复调用返回已有记录。
    """

    statement = (
        insert(RecoveryTask)
        .values(
            tenant_id=tenant_id,
            run_id=run_id,
            approval_id=approval_id,
            attempt=attempt,
            status=RecoveryTaskStatus.PENDING,
        )
        .on_conflict_do_nothing(constraint="uq_recovery_tasks_approval")
        .returning(RecoveryTask)
    )
    task = await db.scalar(statement)
    if task is not None:
        return task
    return await db.scalar(
        select(RecoveryTask).where(RecoveryTask.approval_id == approval_id)
    )


async def claim_next_task(
    db: AsyncSession, *, lease_owner: str, lease_seconds: int
) -> RecoveryTask | None:
    """认领一条可执行的恢复任务，返回认领后的记录。

    可执行 = pending 且已到 available_at，或 running 但租约已过期。
    认领同时递增 fencing_token 并写入租约，调用方提交事务后再执行。
    """

    now = func.clock_timestamp()
    candidate = (
        select(RecoveryTask.id)
        .where(
            RecoveryTask.available_at <= now,
            or_(
                RecoveryTask.status == RecoveryTaskStatus.PENDING,
                and_(
                    RecoveryTask.status == RecoveryTaskStatus.RUNNING,
                    RecoveryTask.lease_expires_at <= now,
                ),
            ),
        )
        .order_by(RecoveryTask.available_at, RecoveryTask.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    return await db.scalar(
        update(RecoveryTask)
        .where(RecoveryTask.id == candidate)
        .values(
            status=RecoveryTaskStatus.RUNNING,
            lease_owner=lease_owner,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
            fencing_token=RecoveryTask.fencing_token + 1,
            attempts=RecoveryTask.attempts + 1,
            last_error=None,
            updated_at=now,
        )
        .returning(RecoveryTask)
    )


def _fence_conditions(
    task: RecoveryTask, fencing_token: int, lease_owner: str
):
    """当前 Worker 仍然持有这条任务租约的条件。"""

    return (
        RecoveryTask.id == task.id,
        RecoveryTask.status == RecoveryTaskStatus.RUNNING,
        RecoveryTask.fencing_token == fencing_token,
        RecoveryTask.lease_owner == lease_owner,
        RecoveryTask.lease_expires_at > func.clock_timestamp(),
    )


async def assert_fence(
    db: AsyncSession,
    task_id: UUID,
    fencing_token: int,
    lease_owner: str,
) -> bool:
    """在调用方事务内锁定并校验租约，供工具副作用写入前使用。"""

    found = await db.scalar(
        select(RecoveryTask.id)
        .where(
            RecoveryTask.id == task_id,
            RecoveryTask.status == RecoveryTaskStatus.RUNNING,
            RecoveryTask.fencing_token == fencing_token,
            RecoveryTask.lease_owner == lease_owner,
            RecoveryTask.lease_expires_at > func.clock_timestamp(),
        )
        .with_for_update()
    )
    return found is not None


async def complete_task(
    db: AsyncSession, task: RecoveryTask, *, fencing_token: int, lease_owner: str
) -> bool:
    """把任务标记为完成；租约已失效时返回 False，调用方不得写回业务结果。"""

    updated = await db.scalar(
        update(RecoveryTask)
        .where(*_fence_conditions(task, fencing_token, lease_owner))
        .values(
            status=RecoveryTaskStatus.COMPLETED,
            lease_owner=None,
            lease_expires_at=None,
            last_error=None,
            updated_at=func.clock_timestamp(),
        )
        .returning(RecoveryTask.id)
    )
    return updated is not None


async def fail_task(
    db: AsyncSession,
    task: RecoveryTask,
    *,
    fencing_token: int,
    lease_owner: str,
    error: str,
    max_attempts: int,
    retry_delay_seconds: int,
) -> RecoveryTaskStatus | None:
    """记录恢复失败：未达上限时放回队列等待重试，达到上限时终止。

    返回更新后的状态；租约失效时返回 None，旧 Worker 不能覆盖新 Worker。
    """

    now = func.clock_timestamp()
    should_retry = task.attempts < max_attempts
    values = {
        "status": (
            RecoveryTaskStatus.PENDING if should_retry else RecoveryTaskStatus.FAILED
        ),
        "lease_owner": None,
        "lease_expires_at": None,
        "last_error": error[:2000],
        "updated_at": now,
    }
    if should_retry:
        values["available_at"] = now + timedelta(seconds=retry_delay_seconds)

    updated = await db.scalar(
        update(RecoveryTask)
        .where(*_fence_conditions(task, fencing_token, lease_owner))
        .values(**values)
        .returning(RecoveryTask.status)
    )
    return updated


async def cancel_tasks_for_run(db: AsyncSession, run_id: UUID) -> None:
    """取消某个 Run 下所有未完成恢复任务，事务由调用方控制。"""

    await db.execute(
        update(RecoveryTask)
        .where(
            RecoveryTask.run_id == run_id,
            RecoveryTask.status.in_(
                [RecoveryTaskStatus.PENDING, RecoveryTaskStatus.RUNNING]
            ),
        )
        .values(
            status=RecoveryTaskStatus.CANCELLED,
            lease_owner=None,
            lease_expires_at=None,
            updated_at=func.clock_timestamp(),
        )
    )


async def cancel_tasks_for_approval(db: AsyncSession, approval_id: UUID) -> None:
    """取消某个审批下的未完成恢复任务，事务由调用方控制。"""

    await db.execute(
        update(RecoveryTask)
        .where(
            RecoveryTask.approval_id == approval_id,
            RecoveryTask.status.in_(
                [RecoveryTaskStatus.PENDING, RecoveryTaskStatus.RUNNING]
            ),
        )
        .values(
            status=RecoveryTaskStatus.CANCELLED,
            lease_owner=None,
            lease_expires_at=None,
            updated_at=func.clock_timestamp(),
        )
    )
