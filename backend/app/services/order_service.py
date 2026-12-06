"""订单查询领域能力。

租户隔离：所有查询都带 tenant_id；
用户权限：客户只能读取自己的订单，跨用户访问抛 PermissionError。
"""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.logistics import (
    FakeLogisticsAdapter,
    LogisticsAdapter,
    LogisticsInfo,
    LogisticsUnavailable,
)
from app.models.order import Order, OrderItem, OrderStatus

READ_PERMISSION = "order:read"

_logistics_adapter: LogisticsAdapter = FakeLogisticsAdapter()


def get_logistics_adapter() -> LogisticsAdapter:
    return _logistics_adapter


def set_logistics_adapter(adapter: LogisticsAdapter) -> None:
    """测试或本地演示时替换物流供应商实现。"""

    global _logistics_adapter
    _logistics_adapter = adapter


async def get_order(
    db: AsyncSession, *, tenant_id: UUID, user_id: UUID, order_id: UUID
) -> Order:
    """按租户 + 用户读取订单；跨租户视为不存在，跨用户视为无权限。"""

    order = await db.scalar(
        select(Order).where(Order.id == order_id, Order.tenant_id == tenant_id)
    )
    if order is None:
        raise ValueError("订单不存在")
    if order.user_id != user_id:
        raise PermissionError("无权访问该订单")
    return order


async def list_orders(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[Order], int]:
    """分页列出当前用户的订单，按创建时间倒序。"""

    conditions = (Order.tenant_id == tenant_id, Order.user_id == user_id)
    total = await db.scalar(select(func.count()).select_from(Order).where(*conditions))
    orders = await db.scalars(
        select(Order)
        .where(*conditions)
        .order_by(Order.created_at.desc(), Order.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(orders), int(total or 0)


async def list_order_items(db: AsyncSession, order_id: UUID) -> list[OrderItem]:
    return list(
        await db.scalars(
            select(OrderItem)
            .where(OrderItem.order_id == order_id)
            .order_by(OrderItem.created_at, OrderItem.sku)
        )
    )


async def get_order_item(
    db: AsyncSession, *, tenant_id: UUID, order_id: UUID, sku: str
) -> OrderItem | None:
    return await db.scalar(
        select(OrderItem).where(
            OrderItem.tenant_id == tenant_id,
            OrderItem.order_id == order_id,
            OrderItem.sku == sku,
        )
    )


async def query_logistics(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    order_id: UUID,
    adapter: LogisticsAdapter | None = None,
) -> LogisticsInfo:
    """查询订单物流；供应商异常原样抛出 LogisticsUnavailable 由上层映射。"""

    order = await get_order(
        db, tenant_id=tenant_id, user_id=user_id, order_id=order_id
    )
    client = adapter or get_logistics_adapter()
    try:
        return await client.query(tenant_id=tenant_id, order_no=order.order_no)
    except LogisticsUnavailable:
        raise
    except Exception as exc:  # 供应商返回了无法解析的报文
        raise LogisticsUnavailable("物流供应商返回异常") from exc


async def create_order(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    user_id: UUID,
    order_no: str,
    status: str = OrderStatus.PAID,
    currency: str = "CNY",
    items: list[dict],
    commit: bool = True,
) -> Order:
    """创建订单与明细（供本地演示与测试构造数据）。金额全部使用 Decimal。"""

    if not items:
        raise ValueError("订单至少需要一个商品")
    total = sum(
        (Decimal(str(item["unit_price"])) * int(item["quantity"]) for item in items),
        Decimal("0"),
    )
    if total <= 0:
        raise ValueError("订单金额必须大于 0")

    order = Order(
        tenant_id=tenant_id,
        user_id=user_id,
        order_no=order_no,
        status=status,
        currency=currency,
        total_amount=total,
    )
    db.add(order)
    await db.flush()

    for item in items:
        db.add(
            OrderItem(
                tenant_id=tenant_id,
                order_id=order.id,
                product_id=str(item["product_id"]),
                sku=str(item["sku"]),
                name=str(item["name"]),
                quantity=int(item["quantity"]),
                unit_price=Decimal(str(item["unit_price"])),
            )
        )
    await db.flush()
    if commit:
        await db.commit()
        await db.refresh(order)
    return order
