"""退款领域服务。

事务与并发：
1. 创建退款时对订单行加锁（SELECT ... FOR UPDATE），并在同一事务内累加
   orders.refunded_amount，数据库 CHECK 约束（refunded <= total）兜底；
2. 幂等键 (tenant_id, idempotency_key) 唯一，重复提交返回同一退款单，
   指纹不一致时拒绝复用；
3. 退款单、Workflow、Outbox 事件在同一事务提交；
4. 外部支付结果未知时进入 UNKNOWN，通过对账解决，禁止直接重试。
"""

import hashlib
import json
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.payment import PaymentAdapter
from app.core.evaluation_write_guard import (
    ensure_draft_write_allowed,
    ensure_payout_allowed,
)
from app.models.audit_log import AuditResult
from app.models.external_operation import ExternalOperationStatus
from app.models.order import REFUNDABLE_ORDER_STATUSES, Order
from app.models.refund import (
    REFUND_ALLOWED_TRANSITIONS,
    Refund,
    RefundStatus,
)
from app.models.workflow import BusinessType, WorkflowStatus, WorkflowStep
from app.services import (
    audit_service,
    business_approval_service,
    external_operation_service,
    outbox_service,
    workflow_service,
)

CREATE_PERMISSION = "refund:create"
READ_PERMISSION = "refund:read"


class RefundConflict(ValueError):
    """退款单当前状态或请求内容与操作冲突。"""


def request_fingerprint(**fields) -> str:
    """对请求关键字段做稳定指纹，用于检测幂等键复用。"""

    payload = json.dumps(fields, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ensure_transition(current: str, target: str) -> None:
    if target not in REFUND_ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise RefundConflict(f"退款状态不允许从 {current} 迁移到 {target}")


def approval_snapshot(refund: Refund, order: Order) -> dict:
    """审批快照：恢复执行前必须用它校验业务数据是否发生变化。"""

    return {
        "refund_id": str(refund.id),
        "order_id": str(refund.order_id),
        "amount": str(refund.amount),
        "currency": refund.currency,
        "reason": refund.reason,
        "business_version": refund.version,
        "order_status": order.status,
    }


async def get_refund(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    refund_id: UUID,
    for_update: bool = False,
) -> Refund:
    statement = select(Refund).where(
        Refund.id == refund_id, Refund.tenant_id == tenant_id
    )
    if for_update:
        statement = statement.with_for_update().execution_options(
            populate_existing=True
        )
    refund = await db.scalar(statement)
    if refund is None:
        raise ValueError("退款单不存在")
    if refund.user_id != user_id:
        raise PermissionError("无权访问该退款单")
    return refund


async def list_refunds(
    db: AsyncSession, *, tenant_id: UUID, user_id: UUID, page: int, page_size: int
) -> list[Refund]:
    return list(
        await db.scalars(
            select(Refund)
            .where(Refund.tenant_id == tenant_id, Refund.user_id == user_id)
            .order_by(Refund.created_at.desc(), Refund.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )


async def _lock_order(
    db: AsyncSession, *, tenant_id: UUID, user_id: UUID, order_id: UUID
) -> Order:
    order = await db.scalar(
        select(Order)
        .where(Order.id == order_id, Order.tenant_id == tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if order is None:
        raise ValueError("订单不存在")
    if order.user_id != user_id:
        raise PermissionError("无权对该订单发起退款")
    return order


async def create_refund(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    order_id: UUID,
    amount: Decimal,
    reason: str,
    idempotency_key: str,
    require_approval: bool = False,
    request_approval: bool = False,
    commit: bool = True,
) -> Refund:
    """创建退款申请；金额校验与订单累计退款在同一事务内完成。

    request_approval=True 时在同一事务内生成业务审批记录（API 直接创建），
    退款进入 AWAITING_APPROVAL，绝不会出现没有审批记录的等待状态。
    """

    require_approval = require_approval or request_approval

    if not isinstance(amount, Decimal):
        amount = Decimal(str(amount))
    if amount <= 0:
        raise ValueError("退款金额必须大于 0")
    if not reason.strip():
        raise ValueError("退款原因不能为空")

    # 评估上下文只允许对合成订单建草稿；普通业务请求不受影响（策略为空）。
    ensure_draft_write_allowed(order_id)

    order = await _lock_order(
        db, tenant_id=tenant_id, user_id=user_id, order_id=order_id
    )
    if order.status not in REFUNDABLE_ORDER_STATUSES:
        raise ValueError("当前订单状态不支持退款")

    remaining = order.total_amount - order.refunded_amount
    if amount > remaining:
        raise ValueError("退款金额超过订单可退金额")

    fingerprint = request_fingerprint(
        order_id=str(order_id), amount=str(amount), reason=reason
    )
    statement = (
        insert(Refund)
        .values(
            tenant_id=tenant_id,
            order_id=order_id,
            user_id=user_id,
            amount=amount,
            currency=order.currency,
            reason=reason,
            status=(
                RefundStatus.AWAITING_APPROVAL
                if require_approval
                else RefundStatus.PENDING
            ),
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
        )
        .on_conflict_do_nothing(constraint="uq_refunds_tenant_idempotency")
        .returning(Refund)
    )
    refund = await db.scalar(statement)
    if refund is None:
        existing = await db.scalar(
            select(Refund).where(
                Refund.tenant_id == tenant_id,
                Refund.idempotency_key == idempotency_key,
            )
        )
        if existing is None:
            raise RuntimeError("退款单未能创建。")
        if existing.request_fingerprint != fingerprint:
            raise RefundConflict("该幂等键已用于另一笔退款申请")
        if commit:
            await db.commit()
            await db.refresh(existing)
        return existing

    # 同一事务内累加订单已退款金额；并发创建时订单行锁保证串行。
    order.refunded_amount = order.refunded_amount + amount

    await workflow_service.start_workflow(
        db,
        tenant_id=tenant_id,
        business_type=BusinessType.REFUND,
        business_id=refund.id,
        idempotency_key=f"refund:{refund.id}",
        step=(
            WorkflowStep.AWAITING_APPROVAL
            if require_approval
            else WorkflowStep.CREATED
        ),
        status=(
            WorkflowStatus.WAITING_APPROVAL
            if require_approval
            else WorkflowStatus.PENDING
        ),
    )
    await outbox_service.enqueue(
        db,
        tenant_id=tenant_id,
        aggregate_type=BusinessType.REFUND,
        aggregate_id=refund.id,
        event_type="refund.created",
        logical_key=f"refund:{refund.id}:created",
        payload={
            "refund_id": str(refund.id),
            "order_id": str(refund.order_id),
            "amount": str(refund.amount),
            "status": refund.status,
        },
    )
    await db.flush()
    # 审计与退款单同事务：审计写入失败会让整笔退款回滚，不会只留业务侧痕迹。
    await audit_service.record_audit(
        db,
        tenant_id=tenant_id,
        actor_id=user_id,
        action=audit_service.REFUND_CREATED,
        resource_type="refund",
        resource_id=refund.id,
        result=AuditResult.SUCCESS,
        after_snapshot={
            "status": refund.status,
            "amount": str(refund.amount),
            "currency": refund.currency,
            "order_id": str(refund.order_id),
        },
        metadata={"requires_approval": require_approval},
    )
    if request_approval:
        approval = await business_approval_service.create_business_approval(
            db,
            tenant_id=tenant_id,
            business_type=BusinessType.REFUND,
            business_id=refund.id,
            title=f"退款申请待审批：{refund.id}",
            description=f"订单 {refund.order_id} 退款 {refund.amount} {refund.currency}",
            snapshot=approval_snapshot(refund, order),
            requested_by=user_id,
        )
        refund.approval_id = approval.id
        await db.flush()
    if commit:
        await db.commit()
        await db.refresh(refund)
    return refund


async def attach_approval(
    db: AsyncSession, refund_id: UUID, approval_id: UUID
) -> None:
    refund = await db.get(Refund, refund_id)
    if refund is None:
        return
    refund.approval_id = approval_id
    await db.flush()


async def assert_approval_snapshot(
    db: AsyncSession,
    *,
    refund_id: UUID,
    snapshot: dict,
    previous_approval=None,
) -> Refund:
    """恢复执行前重新读取业务数据，校验审批快照是否仍然成立。

    任一关键字段或业务版本变化，旧审批都不能直接授权执行：
    业务单据进入明确等待重新审批状态，旧审批立即失效，并生成新的业务审批。
    """

    refund = await db.scalar(
        select(Refund)
        .where(Refund.id == refund_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if refund is None:
        raise ValueError("退款单不存在，无法执行审批")
    order = await db.get(Order, refund.order_id)
    if order is None:
        raise ValueError("关联订单不存在，无法执行审批")

    current = approval_snapshot(refund, order)
    changed = [
        key
        for key in (
            "order_id",
            "amount",
            "currency",
            "business_version",
            "order_status",
        )
        if str(snapshot.get(key)) != str(current.get(key))
    ]
    if changed:
        await _enter_reapproval(
            db, refund, order, previous_approval=previous_approval, changed=changed
        )
        raise RefundConflict("业务数据已变更，旧审批不能继续执行，必须重新审批")
    return refund


async def _enter_reapproval(
    db: AsyncSession,
    refund: Refund,
    order: Order,
    *,
    previous_approval,
    changed: list[str],
) -> None:
    """快照失效：进入等待重新审批，并生成关联原退款单的新审批。"""

    if refund.status == RefundStatus.PENDING:
        _ensure_transition(refund.status, RefundStatus.AWAITING_APPROVAL)
        refund.status = RefundStatus.AWAITING_APPROVAL

    workflow = await workflow_service.get_workflow(
        db, refund.tenant_id, BusinessType.REFUND, refund.id
    )
    if workflow is not None:
        await workflow_service.advance(
            db,
            workflow.id,
            step=WorkflowStep.APPROVAL_STALE,
            # waiting_approval 不会被普通 Worker 认领，避免被误判为失败。
            status=WorkflowStatus.WAITING_APPROVAL,
            error=f"审批快照与业务数据不一致：{','.join(changed)}",
        )

    if previous_approval is not None:
        await business_approval_service.supersede(
            db,
            previous_approval,
            reason="审批快照与业务数据不一致，原审批自动失效",
        )

    approval = await business_approval_service.create_business_approval(
        db,
        tenant_id=refund.tenant_id,
        business_type=BusinessType.REFUND,
        business_id=refund.id,
        title=f"退款重新审批：{refund.id}",
        description=f"业务数据已变更（{','.join(changed)}），需要重新审批",
        snapshot=approval_snapshot(refund, order),
        requested_by=refund.user_id,
    )
    refund.approval_id = approval.id
    refund.last_error = "业务数据已变更，等待重新审批"
    await db.flush()


async def mark_processing(
    db: AsyncSession, refund: Refund, *, approval_id: UUID | None = None
) -> Refund:
    """审批通过后进入出款流程。"""

    ensure_payout_allowed("refund.mark_processing")

    if refund.status == RefundStatus.PENDING:
        _ensure_transition(refund.status, RefundStatus.AWAITING_APPROVAL)
        refund.status = RefundStatus.AWAITING_APPROVAL
    if refund.status == RefundStatus.UNKNOWN:
        raise RefundConflict("退款结果未知，必须先对账")
    _ensure_transition(refund.status, RefundStatus.PROCESSING)
    refund.status = RefundStatus.PROCESSING
    if approval_id is not None:
        refund.approval_id = approval_id
    refund.version += 1
    refund.last_error = None
    await _advance_workflow(
        db,
        refund,
        step=WorkflowStep.EXECUTING_EXTERNAL,
        status=WorkflowStatus.RUNNING,
    )
    await db.flush()
    return refund


async def _advance_workflow(
    db: AsyncSession,
    refund: Refund,
    *,
    step: str,
    status: str,
    error: str | None = None,
) -> None:
    workflow = await workflow_service.get_workflow(
        db, refund.tenant_id, BusinessType.REFUND, refund.id
    )
    if workflow is None:
        return
    await workflow_service.advance(
        db,
        workflow.id,
        step=step,
        status=status,
        error=error,
    )


async def _release_refunded_amount(db: AsyncSession, refund: Refund) -> None:
    """退款未成功时把预占的金额退回订单可退额度。"""

    order = await db.scalar(
        select(Order).where(Order.id == refund.order_id).with_for_update()
    )
    if order is None:
        return
    order.refunded_amount = max(
        Decimal("0"), order.refunded_amount - refund.amount
    )
    await db.flush()


async def apply_external_result(
    db: AsyncSession, refund: Refund, operation_status: str
) -> Refund:
    """把外部操作状态映射为退款状态，并为真实状态变化补写审计。"""

    previous_status = refund.status

    if operation_status == ExternalOperationStatus.SUCCEEDED:
        _ensure_transition(refund.status, RefundStatus.SUCCEEDED)
        refund.status = RefundStatus.SUCCEEDED
        refund.refunded_at = await db.scalar(select(func.clock_timestamp()))
        refund.last_error = None
        await _advance_workflow(
            db,
            refund,
            step=WorkflowStep.COMPLETED,
            status=WorkflowStatus.SUCCEEDED,
        )
    elif operation_status == ExternalOperationStatus.FAILED:
        _ensure_transition(refund.status, RefundStatus.FAILED)
        refund.status = RefundStatus.FAILED
        refund.failure_code = "provider_declined"
        refund.last_error = "支付供应商明确拒绝该笔退款"
        await _release_refunded_amount(db, refund)
        await _advance_workflow(
            db,
            refund,
            step=WorkflowStep.FAILED,
            status=WorkflowStatus.FAILED,
            error=refund.last_error,
        )
    elif operation_status == ExternalOperationStatus.UNKNOWN:
        _ensure_transition(refund.status, RefundStatus.UNKNOWN)
        refund.status = RefundStatus.UNKNOWN
        refund.failure_code = "provider_result_unknown"
        refund.last_error = "支付结果未知，等待对账"
        await _advance_workflow(
            db,
            refund,
            step=WorkflowStep.EXECUTING_EXTERNAL,
            status=WorkflowStatus.RUNNING,
            error=refund.last_error,
        )

    # 轮询会对同一退款反复调用本函数：只有状态真的变化才写审计，
    # 避免把一次出款写成多条重复记录。
    if refund.status != previous_status:
        action = {
            ExternalOperationStatus.SUCCEEDED: audit_service.REFUND_SUCCEEDED,
            ExternalOperationStatus.FAILED: audit_service.REFUND_FAILED,
            ExternalOperationStatus.UNKNOWN: audit_service.REFUND_UNKNOWN,
        }.get(operation_status)
        if action is not None:
            await audit_service.record_audit(
                db,
                tenant_id=refund.tenant_id,
                # 出款由后台 Worker 触发，没有自然人操作者。
                actor_id=None,
                action=action,
                resource_type="refund",
                resource_id=refund.id,
                result=(
                    AuditResult.SUCCESS
                    if action == audit_service.REFUND_SUCCEEDED
                    else AuditResult.FAILURE
                ),
                before_snapshot={"status": previous_status},
                after_snapshot={
                    "status": refund.status,
                    "failure_code": refund.failure_code,
                },
                metadata={"source": "payment_worker"},
            )

    await db.flush()
    return refund


async def cancel(
    db: AsyncSession,
    refund: Refund,
    *,
    code: str,
    message: str,
    actor_id: UUID | None = None,
) -> Refund:
    """取消退款（审批拒绝、超时、撤销都走这里），并同步 Workflow。"""

    if refund.status in (
        RefundStatus.SUCCEEDED,
        RefundStatus.FAILED,
        RefundStatus.CANCELLED,
    ):
        return refund
    previous_status = refund.status
    _ensure_transition(refund.status, RefundStatus.CANCELLED)
    refund.status = RefundStatus.CANCELLED
    refund.failure_code = code
    refund.last_error = message[:500]
    refund.version += 1
    await _release_refunded_amount(db, refund)
    await _advance_workflow(
        db,
        refund,
        step=WorkflowStep.CANCELLED,
        status=WorkflowStatus.CANCELLED,
        error=message,
    )
    await outbox_service.enqueue(
        db,
        tenant_id=refund.tenant_id,
        aggregate_type=BusinessType.REFUND,
        aggregate_id=refund.id,
        event_type="refund.cancelled",
        logical_key=f"refund:{refund.id}:cancelled",
        payload={
            "refund_id": str(refund.id),
            "status": refund.status,
            "code": code,
        },
    )
    await audit_service.record_audit(
        db,
        tenant_id=refund.tenant_id,
        actor_id=actor_id,
        action=audit_service.REFUND_CANCELLED,
        resource_type="refund",
        resource_id=refund.id,
        result=AuditResult.SUCCESS,
        before_snapshot={"status": previous_status},
        after_snapshot={"status": refund.status, "failure_code": code},
    )
    await db.flush()
    return refund


async def process_refund(
    db: AsyncSession,
    refund: Refund,
    *,
    adapter: PaymentAdapter | None = None,
) -> Refund:
    """推进退款出款：创建/复用外部操作 → 执行或对账 → 回写退款状态。

    该函数只依赖数据库状态，可被 Worker 在重启后重复调用：
    已成功的退款直接返回，未知的退款先对账。
    """

    ensure_payout_allowed("refund.process_refund")

    if refund.status in (
        RefundStatus.SUCCEEDED,
        RefundStatus.FAILED,
        RefundStatus.CANCELLED,
    ):
        return refund
    if refund.status == RefundStatus.PENDING:
        raise RefundConflict("退款尚未通过审批，不能发起出款")

    key = external_operation_service.stable_idempotency_key(
        external_operation_service.PAYMENT_PROVIDER, BusinessType.REFUND, refund.id
    )
    operation, _ = await external_operation_service.get_or_create(
        db,
        tenant_id=refund.tenant_id,
        provider=external_operation_service.PAYMENT_PROVIDER,
        operation_type="refund",
        business_type=BusinessType.REFUND,
        business_id=refund.id,
        idempotency_key=key,
        request_snapshot={
            "refund_id": str(refund.id),
            "order_id": str(refund.order_id),
            "amount": str(refund.amount),
            "currency": refund.currency,
        },
    )
    refund.external_operation_id = operation.id

    if refund.status == RefundStatus.UNKNOWN:
        operation = await external_operation_service.reconcile(
            db, operation, adapter=adapter
        )
        if operation.status == ExternalOperationStatus.UNKNOWN:
            refund.last_error = operation.last_error
            await db.flush()
            return refund
        # 对账把「未知」变成了确定结果：单独记一条审计，
        # 与后续 refund.succeeded / refund.failed 并不重复。
        await audit_service.record_audit(
            db,
            tenant_id=refund.tenant_id,
            actor_id=None,
            action=audit_service.REFUND_RECONCILED,
            resource_type="refund",
            resource_id=refund.id,
            result=AuditResult.SUCCESS,
            before_snapshot={"external_status": ExternalOperationStatus.UNKNOWN},
            after_snapshot={"external_status": operation.status},
            metadata={"source": "reconciliation"},
        )
        if operation.status in (
            ExternalOperationStatus.SUCCEEDED,
            ExternalOperationStatus.FAILED,
        ):
            return await apply_external_result(db, refund, operation.status)
        # 对账确认未成功且安全：允许重新执行。

    operation = await external_operation_service.execute(
        db,
        operation,
        amount=refund.amount,
        currency=refund.currency,
        adapter=adapter,
    )
    return await apply_external_result(db, refund, operation.status)
