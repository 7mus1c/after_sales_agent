"""审批终止时同步售后业务状态。

审批被拒绝 / 超时 / 撤销时，Run 可能永远不会恢复执行，因此不能只依赖
工具恢复路径来取消业务单据：这里按审批快照里的 business_snapshot
直接定位退款 / 换货并做幂等取消。
"""

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.approval import Approval
from app.models.exchange import Exchange, ExchangeStatus
from app.models.refund import Refund, RefundStatus
from app.models.workflow import BusinessType, WorkflowStatus, WorkflowStep
from app.services import exchange_service, refund_service, workflow_service

logger = logging.getLogger(__name__)

# 只有尚未进入出款/履约的退款才允许由审批终止直接取消。
_CANCELLABLE_REFUND_STATUSES = (RefundStatus.PENDING, RefundStatus.AWAITING_APPROVAL)


def _business_snapshot(approval: Approval) -> dict:
    payload = approval.payload_snapshot or {}
    snapshot = payload.get("business_snapshot")
    return snapshot if isinstance(snapshot, dict) else {}


async def _unlock_workflow(
    db, *, tenant_id, business_type: str, business_id, error: str | None = None
) -> None:
    """把 Workflow 放回可被 Worker 认领的状态（审批已通过）。"""

    workflow = await workflow_service.get_workflow(
        db, tenant_id, business_type, business_id
    )
    if workflow is None:
        return
    await workflow_service.advance(
        db,
        workflow.id,
        step=(
            WorkflowStep.AWAITING_APPROVAL
            if workflow.current_step == WorkflowStep.APPROVAL_STALE
            else workflow.current_step
        ),
        status=WorkflowStatus.PENDING,
        error=error,
    )


async def sync_approval_granted(db: AsyncSession, approval: Approval) -> None:
    """业务审批通过后，把原业务单据交回售后 Worker 继续执行。

    只有已经等待审批的业务单据才会被推进；退款 / 换货在 Worker 侧会再次
    校验审批快照与审批状态，旧审批不能直接授权执行。
    """

    snapshot = _business_snapshot(approval)
    if not snapshot:
        return

    refund_id = snapshot.get("refund_id")
    if refund_id:
        refund = await db.scalar(
            select(Refund)
            .where(Refund.id == refund_id, Refund.tenant_id == approval.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if refund is not None and refund.status == RefundStatus.AWAITING_APPROVAL:
            refund.approval_id = approval.id
            await _unlock_workflow(
                db,
                tenant_id=refund.tenant_id,
                business_type=BusinessType.REFUND,
                business_id=refund.id,
            )

    exchange_id = snapshot.get("exchange_id")
    if exchange_id:
        exchange = await db.scalar(
            select(Exchange)
            .where(
                Exchange.id == exchange_id,
                Exchange.tenant_id == approval.tenant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            exchange is not None
            and exchange.status == ExchangeStatus.AWAITING_APPROVAL
        ):
            exchange.approval_id = approval.id
            await _unlock_workflow(
                db,
                tenant_id=exchange.tenant_id,
                business_type=BusinessType.EXCHANGE,
                business_id=exchange.id,
            )


async def sync_approval_terminated(
    db: AsyncSession, approval: Approval, *, code: str, message: str
) -> None:
    """审批终止后同步取消关联业务单据与 Workflow（幂等）。"""

    snapshot = _business_snapshot(approval)
    if not snapshot:
        return

    refund_id = snapshot.get("refund_id")
    if refund_id:
        refund = await db.scalar(
            select(Refund)
            .where(Refund.id == refund_id, Refund.tenant_id == approval.tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if refund is not None and refund.status in _CANCELLABLE_REFUND_STATUSES:
            await refund_service.cancel(
                db,
                refund,
                code=code,
                message=message,
                # 审批终止由某个审批人触发时，审计里记录这个人；过期扫描为空。
                actor_id=approval.decided_by,
            )

    exchange_id = snapshot.get("exchange_id")
    if exchange_id:
        exchange = await db.scalar(
            select(Exchange)
            .where(
                Exchange.id == exchange_id,
                Exchange.tenant_id == approval.tenant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if exchange is not None:
            await exchange_service.cancel(
                db, exchange, code=code, message=message
            )
