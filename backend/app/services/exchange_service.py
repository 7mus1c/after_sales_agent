"""换货领域服务。

换货在执行阶段先做幂等库存预留，再推进状态；
审批快照包含原/目标商品与数量，恢复执行前必须重新校验。
"""

import hashlib
import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.evaluation_write_guard import (
    ensure_draft_write_allowed,
    ensure_payout_allowed,
)
from app.models.exchange import (
    EXCHANGE_ALLOWED_TRANSITIONS,
    Exchange,
    ExchangeStatus,
)
from app.models.order import REFUNDABLE_ORDER_STATUSES, Order, OrderItem
from app.models.workflow import BusinessType, WorkflowStatus, WorkflowStep
from app.services import (
    business_approval_service,
    inventory_service,
    outbox_service,
    workflow_service,
)

CREATE_PERMISSION = "exchange:create"
READ_PERMISSION = "exchange:read"


class ExchangeConflict(ValueError):
    """换货单当前状态或请求内容与操作冲突。"""


def _ensure_transition(current: str, target: str) -> None:
    if target not in EXCHANGE_ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise ExchangeConflict(f"换货状态不允许从 {current} 迁移到 {target}")


def request_fingerprint(**fields) -> str:
    payload = json.dumps(fields, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def approval_snapshot(exchange: Exchange) -> dict:
    return {
        "exchange_id": str(exchange.id),
        "order_id": str(exchange.order_id),
        "original_product_id": exchange.original_product_id,
        "original_sku": exchange.original_sku,
        "target_product_id": exchange.target_product_id,
        "target_sku": exchange.target_sku,
        "quantity": exchange.quantity,
        "business_version": exchange.version,
    }


async def get_exchange(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    exchange_id: UUID,
    for_update: bool = False,
) -> Exchange:
    statement = select(Exchange).where(
        Exchange.id == exchange_id, Exchange.tenant_id == tenant_id
    )
    if for_update:
        statement = statement.with_for_update().execution_options(
            populate_existing=True
        )
    exchange = await db.scalar(statement)
    if exchange is None:
        raise ValueError("换货单不存在")
    if exchange.user_id != user_id:
        raise PermissionError("无权访问该换货单")
    return exchange


async def create_exchange(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    order_id: UUID,
    sku: str,
    target_product_id: str,
    target_sku: str,
    quantity: int,
    reason: str,
    idempotency_key: str,
    require_approval: bool = False,
    request_approval: bool = False,
    commit: bool = True,
) -> Exchange:
    """创建换货申请；库存预留在审批通过后的执行阶段完成。

    request_approval=True 时在同一事务内生成业务审批记录（API 直接创建），
    换货进入 AWAITING_APPROVAL，Worker 在审批通过前不会预留库存。
    """

    require_approval = require_approval or request_approval

    if quantity <= 0:
        raise ValueError("换货数量必须大于 0")
    if not reason.strip():
        raise ValueError("换货原因不能为空")

    # 评估上下文只允许对合成订单建草稿；普通业务请求不受影响（策略为空）。
    ensure_draft_write_allowed(order_id)

    order = await db.scalar(
        select(Order)
        .where(Order.id == order_id, Order.tenant_id == tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if order is None:
        raise ValueError("订单不存在")
    if order.user_id != user_id:
        raise PermissionError("无权对该订单发起换货")
    if order.status not in REFUNDABLE_ORDER_STATUSES:
        raise ValueError("当前订单状态不支持换货")

    item = await db.scalar(
        select(OrderItem).where(
            OrderItem.order_id == order_id,
            OrderItem.sku == sku,
        )
    )
    if item is None:
        raise ValueError("订单中不存在该商品")
    if target_sku == sku:
        raise ValueError("目标商品不能与原商品相同")
    if quantity > item.quantity:
        raise ValueError("换货数量超过购买数量")

    fingerprint = request_fingerprint(
        order_id=str(order_id),
        sku=sku,
        target_sku=target_sku,
        quantity=quantity,
    )
    statement = (
        insert(Exchange)
        .values(
            tenant_id=tenant_id,
            order_id=order_id,
            user_id=user_id,
            order_item_id=item.id,
            original_product_id=item.product_id,
            original_sku=item.sku,
            target_product_id=target_product_id,
            target_sku=target_sku,
            quantity=quantity,
            reason=reason,
            status=(
                ExchangeStatus.AWAITING_APPROVAL
                if require_approval
                else ExchangeStatus.PENDING
            ),
            idempotency_key=idempotency_key,
            request_fingerprint=fingerprint,
        )
        .on_conflict_do_nothing(constraint="uq_exchanges_tenant_idempotency")
        .returning(Exchange)
    )
    exchange = await db.scalar(statement)
    if exchange is None:
        existing = await db.scalar(
            select(Exchange).where(
                Exchange.tenant_id == tenant_id,
                Exchange.idempotency_key == idempotency_key,
            )
        )
        if existing is None:
            raise RuntimeError("换货单未能创建。")
        if existing.request_fingerprint != fingerprint:
            raise ExchangeConflict("该幂等键已用于另一笔换货申请")
        if commit:
            await db.commit()
            await db.refresh(existing)
        return existing

    await workflow_service.start_workflow(
        db,
        tenant_id=tenant_id,
        business_type=BusinessType.EXCHANGE,
        business_id=exchange.id,
        idempotency_key=f"exchange:{exchange.id}",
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
        aggregate_type=BusinessType.EXCHANGE,
        aggregate_id=exchange.id,
        event_type="exchange.created",
        logical_key=f"exchange:{exchange.id}:created",
        payload={
            "exchange_id": str(exchange.id),
            "order_id": str(exchange.order_id),
            "status": exchange.status,
        },
    )
    await db.flush()
    if request_approval:
        approval = await business_approval_service.create_business_approval(
            db,
            tenant_id=tenant_id,
            business_type=BusinessType.EXCHANGE,
            business_id=exchange.id,
            title=f"换货申请待审批：{exchange.id}",
            description=(
                f"订单 {exchange.order_id} 换货 {exchange.quantity} 件"
                f"（{exchange.original_sku} → {exchange.target_sku}）"
            ),
            snapshot=approval_snapshot(exchange),
            requested_by=user_id,
        )
        exchange.approval_id = approval.id
        await db.flush()
    if commit:
        await db.commit()
        await db.refresh(exchange)
    return exchange


async def assert_approval_snapshot(
    db: AsyncSession, *, exchange_id: UUID, snapshot: dict, previous_approval=None
) -> Exchange:
    """恢复执行前校验换货关键字段与业务版本，变化则要求重新审批。"""

    exchange = await db.scalar(
        select(Exchange)
        .where(Exchange.id == exchange_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if exchange is None:
        raise ValueError("换货单不存在，无法执行审批")

    current = approval_snapshot(exchange)
    changed = [
        key
        for key in (
            "order_id",
            "original_sku",
            "target_sku",
            "quantity",
            "business_version",
        )
        if str(snapshot.get(key)) != str(current.get(key))
    ]
    if changed:
        await _enter_reapproval(
            db, exchange, previous_approval=previous_approval, changed=changed
        )
        raise ExchangeConflict("业务数据已变更，旧审批不能继续执行，必须重新审批")
    return exchange


async def _enter_reapproval(
    db: AsyncSession,
    exchange: Exchange,
    *,
    previous_approval,
    changed: list[str],
) -> None:
    """快照失效：进入等待重新审批，并生成关联原换货单的新审批。"""

    if exchange.status == ExchangeStatus.PENDING:
        _ensure_transition(exchange.status, ExchangeStatus.AWAITING_APPROVAL)
        exchange.status = ExchangeStatus.AWAITING_APPROVAL

    workflow = await workflow_service.get_workflow(
        db, exchange.tenant_id, BusinessType.EXCHANGE, exchange.id
    )
    if workflow is not None:
        await workflow_service.advance(
            db,
            workflow.id,
            step=WorkflowStep.APPROVAL_STALE,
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
        tenant_id=exchange.tenant_id,
        business_type=BusinessType.EXCHANGE,
        business_id=exchange.id,
        title=f"换货重新审批：{exchange.id}",
        description=f"业务数据已变更（{','.join(changed)}），需要重新审批",
        snapshot=approval_snapshot(exchange),
        requested_by=exchange.user_id,
    )
    exchange.approval_id = approval.id
    exchange.last_error = "业务数据已变更，等待重新审批"
    await db.flush()


async def _advance_workflow(
    db: AsyncSession,
    exchange: Exchange,
    *,
    step: str,
    status: str,
    error: str | None = None,
) -> None:
    workflow = await workflow_service.get_workflow(
        db, exchange.tenant_id, BusinessType.EXCHANGE, exchange.id
    )
    if workflow is None:
        return
    await workflow_service.advance(
        db, workflow.id, step=step, status=status, error=error
    )


async def process_exchange(
    db: AsyncSession,
    exchange: Exchange,
    *,
    approval_id: UUID | None = None,
) -> Exchange:
    """推进换货：幂等预留库存 → 受理完成。

    该函数只依赖数据库状态，Worker 重试不会重复预留库存。
    """

    ensure_payout_allowed("exchange.process_exchange")

    if exchange.status in (
        ExchangeStatus.SUCCEEDED,
        ExchangeStatus.FAILED,
        ExchangeStatus.CANCELLED,
    ):
        return exchange
    if exchange.status == ExchangeStatus.AWAITING_APPROVAL:
        _ensure_transition(exchange.status, ExchangeStatus.RESERVED)
        exchange.status = ExchangeStatus.RESERVED
    if exchange.status == ExchangeStatus.PENDING:
        # API 直接受理（未走审批）时，先进入预留阶段。
        exchange.status = ExchangeStatus.RESERVED

    reservation = await inventory_service.reserve(
        db,
        tenant_id=exchange.tenant_id,
        business_type=BusinessType.EXCHANGE,
        business_id=exchange.id,
        product_id=exchange.target_product_id,
        quantity=exchange.quantity,
    )
    exchange.inventory_reservation_id = reservation.id
    if approval_id is not None:
        exchange.approval_id = approval_id

    _ensure_transition(exchange.status, ExchangeStatus.PROCESSING)
    exchange.status = ExchangeStatus.PROCESSING
    exchange.version += 1
    await _advance_workflow(
        db,
        exchange,
        step=WorkflowStep.RESERVING_INVENTORY,
        status=WorkflowStatus.RUNNING,
    )

    _ensure_transition(exchange.status, ExchangeStatus.SUCCEEDED)
    exchange.status = ExchangeStatus.SUCCEEDED
    exchange.last_error = None
    await _advance_workflow(
        db,
        exchange,
        step=WorkflowStep.COMPLETED,
        status=WorkflowStatus.SUCCEEDED,
    )
    await outbox_service.enqueue(
        db,
        tenant_id=exchange.tenant_id,
        aggregate_type=BusinessType.EXCHANGE,
        aggregate_id=exchange.id,
        event_type="exchange.succeeded",
        logical_key=f"exchange:{exchange.id}:succeeded",
        payload={
            "exchange_id": str(exchange.id),
            "status": exchange.status,
        },
    )
    await db.flush()
    return exchange


async def cancel(
    db: AsyncSession, exchange: Exchange, *, code: str, message: str
) -> Exchange:
    """取消换货并释放库存预留（幂等）。"""

    if exchange.status in (
        ExchangeStatus.SUCCEEDED,
        ExchangeStatus.CANCELLED,
    ):
        return exchange
    _ensure_transition(exchange.status, ExchangeStatus.CANCELLED)
    exchange.status = ExchangeStatus.CANCELLED
    exchange.last_error = message[:500]
    exchange.version += 1
    await inventory_service.release(
        db,
        tenant_id=exchange.tenant_id,
        business_type=BusinessType.EXCHANGE,
        business_id=exchange.id,
        product_id=exchange.target_product_id,
    )
    await _advance_workflow(
        db,
        exchange,
        step=WorkflowStep.CANCELLED,
        status=WorkflowStatus.CANCELLED,
        error=message,
    )
    await outbox_service.enqueue(
        db,
        tenant_id=exchange.tenant_id,
        aggregate_type=BusinessType.EXCHANGE,
        aggregate_id=exchange.id,
        event_type="exchange.cancelled",
        logical_key=f"exchange:{exchange.id}:cancelled",
        payload={"exchange_id": str(exchange.id), "code": code},
    )
    await db.flush()
    return exchange
