"""库存预留与释放（本地 Fake 实现）。

幂等保证：
1. (tenant_id, business_type, business_id, product_id) 唯一，
   重复预留只会命中同一条记录，不会重复扣减库存；
2. 扣减库存使用带条件的原子 UPDATE（available_quantity >= quantity），
   并发预留不会出现负库存；
3. 释放同样幂等：已释放的预留再次释放直接返回；
4. 调用方必须把预留与业务写入放在同一个事务里，Worker 重试不会重复预留。
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.inventory import (
    InventoryReservation,
    InventoryStock,
    ReservationStatus,
)


class InsufficientStock(ValueError):
    """库存不足。"""


async def set_stock(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    product_id: str,
    available_quantity: int,
    commit: bool = False,
) -> InventoryStock:
    """设置商品可用库存（测试/本地演示用），已存在则覆盖。"""

    stock = await db.scalar(
        select(InventoryStock)
        .where(
            InventoryStock.tenant_id == tenant_id,
            InventoryStock.product_id == product_id,
        )
        .with_for_update()
    )
    if stock is None:
        stock = InventoryStock(
            tenant_id=tenant_id,
            product_id=product_id,
            available_quantity=available_quantity,
        )
        db.add(stock)
    else:
        stock.available_quantity = available_quantity
    await db.flush()
    if commit:
        await db.commit()
    return stock


async def get_stock(
    db: AsyncSession, *, tenant_id: UUID, product_id: str
) -> InventoryStock | None:
    return await db.scalar(
        select(InventoryStock).where(
            InventoryStock.tenant_id == tenant_id,
            InventoryStock.product_id == product_id,
        )
    )


async def reserve(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    business_type: str,
    business_id: UUID,
    product_id: str,
    quantity: int,
) -> InventoryReservation:
    """幂等预留库存，事务由调用方控制。

    同一业务单据对同一商品重复预留直接返回已有记录，不再扣减库存。
    """

    if quantity <= 0:
        raise ValueError("预留数量必须大于 0")

    statement = (
        insert(InventoryReservation)
        .values(
            tenant_id=tenant_id,
            product_id=product_id,
            quantity=quantity,
            status=ReservationStatus.RESERVED,
            business_type=business_type,
            business_id=business_id,
        )
        .on_conflict_do_nothing(
            constraint="uq_inventory_reservations_business_product"
        )
        .returning(InventoryReservation)
    )
    reservation = await db.scalar(statement)

    if reservation is None:
        existing = await db.scalar(
            select(InventoryReservation)
            .where(
                InventoryReservation.tenant_id == tenant_id,
                InventoryReservation.business_type == business_type,
                InventoryReservation.business_id == business_id,
                InventoryReservation.product_id == product_id,
            )
            .with_for_update()
        )
        if existing is None:
            raise RuntimeError("库存预留记录未能创建。")
        if existing.status == ReservationStatus.RELEASED:
            raise ValueError("库存预留已释放，不能重复使用")
        # 已有有效预留：幂等返回，不重复扣减。
        return existing

    result = await db.execute(
        update(InventoryStock)
        .where(
            InventoryStock.tenant_id == tenant_id,
            InventoryStock.product_id == product_id,
            InventoryStock.available_quantity >= quantity,
        )
        .values(
            available_quantity=InventoryStock.available_quantity - quantity,
            reserved_quantity=InventoryStock.reserved_quantity + quantity,
        )
    )
    if result.rowcount == 0:
        # 事务回滚后刚插入的预留记录也会一起消失。
        raise InsufficientStock("库存不足，无法完成换货预留")

    await db.flush()
    return reservation


async def release(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    business_type: str,
    business_id: UUID,
    product_id: str,
) -> InventoryReservation | None:
    """幂等释放预留：已释放直接返回，不重复回补库存。"""

    reservation = await db.scalar(
        select(InventoryReservation)
        .where(
            InventoryReservation.tenant_id == tenant_id,
            InventoryReservation.business_type == business_type,
            InventoryReservation.business_id == business_id,
            InventoryReservation.product_id == product_id,
        )
        .with_for_update()
    )
    if reservation is None:
        return None
    if reservation.status == ReservationStatus.RELEASED:
        return reservation

    now: datetime = await db.scalar(select(func.clock_timestamp()))
    reservation.status = ReservationStatus.RELEASED
    reservation.released_at = now

    await db.execute(
        update(InventoryStock)
        .where(
            InventoryStock.tenant_id == tenant_id,
            InventoryStock.product_id == product_id,
        )
        .values(
            available_quantity=InventoryStock.available_quantity + reservation.quantity,
            reserved_quantity=InventoryStock.reserved_quantity - reservation.quantity,
        )
    )
    await db.flush()
    return reservation
