"""售后业务 Workflow 的持久化推进。

设计要点：
1. 每个业务单据只有一条 Workflow，唯一约束 (tenant_id, business_type, business_id)；
2. 每次推进都从数据库读取业务单据的真实状态，Worker 重启后可直接恢复；
3. 认领沿用第十一章的租约 + fencing token：旧 Worker 无法写回新进度；
4. last_error 只保存安全摘要，不写入堆栈或供应商原始报文。
"""

from datetime import timedelta
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.workflow import (
    AfterSalesWorkflow,
    WorkflowStatus,
    WorkflowStep,
)

# 需要 Worker 继续推进的状态：pending/running。
# waiting_approval 必须等审批决策，不能被后台扫描直接推进。
RECOVERABLE_STATUSES = (WorkflowStatus.PENDING, WorkflowStatus.RUNNING)

# 进入等待审批后不再由后台推进，必须立即释放租约；
# 否则审批通过、Workflow 重新排队后会被旧租约挡住，无法被再次认领。
LEASE_RELEASE_STATUSES = (WorkflowStatus.WAITING_APPROVAL,)


def safe_error(message: str, limit: int = 500) -> str:
    """把异常信息压成安全摘要：单行、限长，避免写入堆栈。"""

    first_line = message.strip().splitlines()[0] if message.strip() else "未知错误"
    return first_line[:limit]


async def start_workflow(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    business_type: str,
    business_id: UUID,
    idempotency_key: str,
    step: str = WorkflowStep.CREATED,
    status: str = WorkflowStatus.PENDING,
) -> AfterSalesWorkflow:
    """创建（或复用）业务 Workflow，事务由调用方控制。

    (tenant_id, business_type, business_id) 唯一：同一业务单据重复创建
    只会得到同一条 Workflow，天然幂等。
    """

    statement = (
        insert(AfterSalesWorkflow)
        .values(
            tenant_id=tenant_id,
            business_type=business_type,
            business_id=business_id,
            current_step=step,
            status=status,
            idempotency_key=idempotency_key,
        )
        .on_conflict_do_nothing(constraint="uq_workflows_business")
        .returning(AfterSalesWorkflow)
    )
    workflow = await db.scalar(statement)
    if workflow is not None:
        return workflow

    return await db.scalar(
        select(AfterSalesWorkflow).where(
            AfterSalesWorkflow.tenant_id == tenant_id,
            AfterSalesWorkflow.business_type == business_type,
            AfterSalesWorkflow.business_id == business_id,
        )
    )


async def get_workflow(
    db: AsyncSession, tenant_id: UUID, business_type: str, business_id: UUID
) -> AfterSalesWorkflow | None:
    return await db.scalar(
        select(AfterSalesWorkflow).where(
            AfterSalesWorkflow.tenant_id == tenant_id,
            AfterSalesWorkflow.business_type == business_type,
            AfterSalesWorkflow.business_id == business_id,
        )
    )


async def lock_workflow(
    db: AsyncSession, workflow_id: UUID
) -> AfterSalesWorkflow | None:
    """锁住 Workflow 行并强制刷新，保证 version/status 读取的是最新值。"""

    return await db.scalar(
        select(AfterSalesWorkflow)
        .where(AfterSalesWorkflow.id == workflow_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def advance(
    db: AsyncSession,
    workflow_id: UUID,
    *,
    step: str | None = None,
    status: str | None = None,
    error: str | None = None,
    increment_retry: bool = False,
    retry_backoff_seconds: int | None = None,
    fencing_token: int | None = None,
    lease_owner: str | None = None,
) -> AfterSalesWorkflow | None:
    """推进 Workflow 一步，事务由调用方控制。

    传入 fencing_token 时先校验租约：旧 Worker 的写回直接丢弃（返回 None）。
    """

    workflow = await lock_workflow(db, workflow_id)
    if workflow is None:
        return None
    if fencing_token is not None:
        if (
            workflow.fencing_token != fencing_token
            or workflow.lease_owner != lease_owner
        ):
            return None

    if step is not None:
        workflow.current_step = step
    if status is not None:
        workflow.status = status
    workflow.last_error = safe_error(error) if error else None
    if increment_retry:
        workflow.retry_count += 1
    if status in LEASE_RELEASE_STATUSES and retry_backoff_seconds is None:
        # 业务服务内部的推进不持有 fence，不能在 Worker 写回前提前释放租约；
        # 由 Worker 带 fencing_token 的最终写回负责释放。
        if fencing_token is not None or workflow.lease_owner is None:
            workflow.lease_owner = None
            workflow.lease_expires_at = None
    if retry_backoff_seconds is not None:
        # 失败退避：释放租约并推迟下次认领，避免忙循环。
        workflow.lease_owner = None
        workflow.lease_expires_at = await db.scalar(
            select(func.clock_timestamp())
        ) + timedelta(seconds=retry_backoff_seconds)
    workflow.version += 1
    await db.flush()
    return workflow


async def claim_workflows(
    db: AsyncSession,
    *,
    lease_owner: str,
    lease_seconds: int,
    limit: int = 5,
) -> list[AfterSalesWorkflow]:
    """认领可推进的 Workflow（FOR UPDATE SKIP LOCKED），调用方提交后执行。

    可认领 = pending/running，且没有租约或租约已过期。
    每次认领递增 fencing_token，旧 Worker 随后的写回会失败。
    """

    now = func.clock_timestamp()
    ids = (
        await db.scalars(
            select(AfterSalesWorkflow.id)
            .where(
                AfterSalesWorkflow.status.in_(RECOVERABLE_STATUSES),
                or_(
                    AfterSalesWorkflow.lease_expires_at.is_(None),
                    AfterSalesWorkflow.lease_expires_at <= now,
                ),
            )
            .order_by(AfterSalesWorkflow.updated_at, AfterSalesWorkflow.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()

    claimed: list[AfterSalesWorkflow] = []
    for workflow_id in ids:
        workflow = await db.scalar(
            select(AfterSalesWorkflow)
            .where(AfterSalesWorkflow.id == workflow_id)
            .execution_options(populate_existing=True)
        )
        if workflow is None:
            continue
        workflow.lease_owner = lease_owner
        workflow.lease_expires_at = await db.scalar(
            select(func.clock_timestamp())
        ) + timedelta(seconds=lease_seconds)
        workflow.fencing_token += 1
        claimed.append(workflow)
    await db.flush()
    return claimed


async def assert_fence(
    db: AsyncSession,
    workflow_id: UUID,
    fencing_token: int,
    lease_owner: str,
) -> bool:
    """校验当前 Worker 是否仍持有租约（行锁由调用方事务持有）。"""

    workflow = await lock_workflow(db, workflow_id)
    if workflow is None:
        return False
    return (
        workflow.fencing_token == fencing_token
        and workflow.lease_owner == lease_owner
        and workflow.lease_expires_at is not None
    )


async def release_lease(db: AsyncSession, workflow_id: UUID) -> None:
    workflow = await lock_workflow(db, workflow_id)
    if workflow is None:
        return
    workflow.lease_owner = None
    workflow.lease_expires_at = None


async def list_running(
    db: AsyncSession, tenant_id: UUID, limit: int = 20
) -> list[AfterSalesWorkflow]:
    return list(
        await db.scalars(
            select(AfterSalesWorkflow)
            .where(
                AfterSalesWorkflow.tenant_id == tenant_id,
                and_(
                    AfterSalesWorkflow.status != WorkflowStatus.SUCCEEDED,
                    AfterSalesWorkflow.status != WorkflowStatus.CANCELLED,
                ),
            )
            .order_by(AfterSalesWorkflow.updated_at.desc())
            .limit(limit)
        )
    )
