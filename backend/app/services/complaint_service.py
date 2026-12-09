"""投诉领域服务：创建、升级、处理状态流转与操作审计。

升级必须记录操作者、原因、原等级与新等级，审计行只追加不修改。
"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.evaluation_write_guard import ensure_payout_allowed
from app.models.complaint import (
    COMPLAINT_ALLOWED_TRANSITIONS,
    Complaint,
    ComplaintAction,
    ComplaintActionType,
    ComplaintLevel,
    ComplaintStatus,
)
from app.models.ticket import Ticket
from app.models.workflow import BusinessType, WorkflowStatus, WorkflowStep
from app.services import outbox_service, workflow_service

CREATE_PERMISSION = "complaint:create"
UPDATE_PERMISSION = "complaint:update"
READ_PERMISSION = "complaint:read"

# 等级从低到高的顺序，升级只允许往上走。
LEVEL_ORDER: dict[str, int] = {
    ComplaintLevel.LOW: 0,
    ComplaintLevel.MEDIUM: 1,
    ComplaintLevel.HIGH: 2,
    ComplaintLevel.CRITICAL: 3,
}


class ComplaintConflict(ValueError):
    """投诉当前状态或等级与操作冲突。"""


def _ensure_transition(current: str, target: str) -> None:
    if target not in COMPLAINT_ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise ComplaintConflict(f"投诉状态不允许从 {current} 迁移到 {target}")


async def get_complaint(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    complaint_id: UUID,
    for_update: bool = False,
) -> Complaint:
    statement = select(Complaint).where(
        Complaint.id == complaint_id, Complaint.tenant_id == tenant_id
    )
    if for_update:
        statement = statement.with_for_update().execution_options(
            populate_existing=True
        )
    complaint = await db.scalar(statement)
    if complaint is None:
        raise ValueError("投诉不存在")
    return complaint


async def list_complaints(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    page: int = 1,
    page_size: int = 20,
) -> list[Complaint]:
    return list(
        await db.scalars(
            select(Complaint)
            .where(Complaint.tenant_id == tenant_id)
            .order_by(Complaint.created_at.desc(), Complaint.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )


async def list_actions(
    db: AsyncSession, *, tenant_id: UUID, complaint_id: UUID
) -> list[ComplaintAction]:
    return list(
        await db.scalars(
            select(ComplaintAction)
            .where(
                ComplaintAction.tenant_id == tenant_id,
                ComplaintAction.complaint_id == complaint_id,
            )
            .order_by(ComplaintAction.created_at, ComplaintAction.id)
        )
    )


async def _audit(
    db: AsyncSession,
    *,
    complaint: Complaint,
    action_type: str,
    actor_id: UUID,
    reason: str | None = None,
    from_level: str | None = None,
    to_level: str | None = None,
    detail: dict | None = None,
) -> ComplaintAction:
    action = ComplaintAction(
        tenant_id=complaint.tenant_id,
        complaint_id=complaint.id,
        action_type=action_type,
        actor_id=actor_id,
        reason=reason,
        from_level=from_level,
        to_level=to_level,
        detail=detail,
    )
    db.add(action)
    await db.flush()
    return action


async def create_complaint(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    title: str,
    description: str,
    level: str = ComplaintLevel.MEDIUM,
    order_id: UUID | None = None,
    ticket_id: UUID | None = None,
    commit: bool = True,
) -> Complaint:
    """创建投诉。order_id/ticket_id 必须属于当前租户。"""

    if not title.strip():
        raise ValueError("投诉标题不能为空")
    if not description.strip():
        raise ValueError("投诉描述不能为空")
    if level not in LEVEL_ORDER:
        raise ValueError("投诉等级不合法")

    if order_id is not None:
        from app.models.order import Order

        order = await db.scalar(
            select(Order).where(Order.id == order_id, Order.tenant_id == tenant_id)
        )
        if order is None:
            raise ValueError("订单不存在")
        if order.user_id != user_id:
            raise PermissionError("无权关联该订单")

    if ticket_id is not None:
        ticket = await db.scalar(
            select(Ticket).where(
                Ticket.id == ticket_id, Ticket.tenant_id == tenant_id
            )
        )
        if ticket is None:
            raise ValueError("工单不存在")
        if ticket.customer_id != user_id:
            raise PermissionError("无权关联该工单")

    complaint = Complaint(
        tenant_id=tenant_id,
        order_id=order_id,
        ticket_id=ticket_id,
        created_by=user_id,
        title=title,
        description=description,
        level=level,
        status=ComplaintStatus.OPEN,
    )
    db.add(complaint)
    await db.flush()

    await _audit(
        db,
        complaint=complaint,
        action_type=ComplaintActionType.CREATED,
        actor_id=user_id,
        reason=None,
        to_level=level,
    )
    await workflow_service.start_workflow(
        db,
        tenant_id=tenant_id,
        business_type=BusinessType.COMPLAINT,
        business_id=complaint.id,
        idempotency_key=f"complaint:{complaint.id}",
        step=WorkflowStep.CREATED,
        status=WorkflowStatus.SUCCEEDED,
    )
    await outbox_service.enqueue(
        db,
        tenant_id=tenant_id,
        aggregate_type=BusinessType.COMPLAINT,
        aggregate_id=complaint.id,
        event_type="complaint.created",
        logical_key=f"complaint:{complaint.id}:created",
        payload={"complaint_id": str(complaint.id), "level": complaint.level},
    )
    if commit:
        await db.commit()
        await db.refresh(complaint)
    return complaint


async def escalate_complaint(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    complaint_id: UUID,
    actor_id: UUID,
    reason: str,
    new_level: str,
    commit: bool = True,
) -> Complaint:
    """升级投诉：等级只能上升，必须填写原因，并写入审计行。"""

    ensure_payout_allowed("complaint.escalate_complaint")

    if not reason.strip():
        raise ValueError("升级原因不能为空")
    complaint = await get_complaint(
        db, tenant_id=tenant_id, complaint_id=complaint_id, for_update=True
    )
    if complaint.status == ComplaintStatus.RESOLVED:
        raise ComplaintConflict("已解决的投诉不能升级")
    if new_level not in LEVEL_ORDER:
        raise ValueError("投诉等级不合法")

    from_level = complaint.level
    if LEVEL_ORDER[new_level] <= LEVEL_ORDER[from_level]:
        raise ComplaintConflict("升级后的等级必须高于原等级")

    complaint.level = new_level
    complaint.escalation_reason = reason[:500]
    await _audit(
        db,
        complaint=complaint,
        action_type=ComplaintActionType.ESCALATED,
        actor_id=actor_id,
        reason=reason,
        from_level=from_level,
        to_level=new_level,
    )
    workflow = await workflow_service.get_workflow(
        db, tenant_id, BusinessType.COMPLAINT, complaint.id
    )
    if workflow is not None:
        await workflow_service.advance(
            db,
            workflow.id,
            step=WorkflowStep.CREATED,
            status=WorkflowStatus.SUCCEEDED,
            increment_retry=False,
        )
    await outbox_service.enqueue(
        db,
        tenant_id=tenant_id,
        aggregate_type=BusinessType.COMPLAINT,
        aggregate_id=complaint.id,
        event_type="complaint.escalated",
        logical_key=f"complaint:{complaint.id}:escalated:{new_level}",
        payload={
            "complaint_id": str(complaint.id),
            "from_level": from_level,
            "to_level": new_level,
        },
    )
    await db.flush()
    if commit:
        await db.commit()
        await db.refresh(complaint)
    return complaint


async def change_status(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    complaint_id: UUID,
    actor_id: UUID,
    new_status: str,
    commit: bool = True,
) -> Complaint:
    """流转投诉处理状态，同样写入审计。"""

    complaint = await get_complaint(
        db, tenant_id=tenant_id, complaint_id=complaint_id, for_update=True
    )
    _ensure_transition(complaint.status, new_status)
    previous = complaint.status
    complaint.status = new_status
    await _audit(
        db,
        complaint=complaint,
        action_type=ComplaintActionType.STATUS_CHANGED,
        actor_id=actor_id,
        detail={"from": previous, "to": new_status},
    )
    await db.flush()
    if commit:
        await db.commit()
        await db.refresh(complaint)
    return complaint
