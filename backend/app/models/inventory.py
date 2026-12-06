"""库存与库存预留。

预留必须幂等：同一个 (tenant_id, business_type, business_id, product_id)
只会扣减一次库存；释放同理，重复调用不会重复回补。
"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ReservationStatus(StrEnum):
    """库存预留状态。"""

    RESERVED = "reserved"
    RELEASED = "released"


def _sql_in(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


class InventoryStock(Base):
    """商品可用库存（Fake/本地实现，可替换为真实仓储系统）。"""

    __tablename__ = "inventory_stocks"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="库存记录唯一 ID",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    product_id: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="商品编号"
    )
    available_quantity: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="可用库存数量"
    )
    reserved_quantity: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
        comment="已预留数量",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="最后更新时间",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_inventory_stocks_tenant"
        ),
        UniqueConstraint(
            "tenant_id", "product_id", name="uq_inventory_stocks_tenant_product"
        ),
        CheckConstraint(
            "available_quantity >= 0", name="ck_inventory_stocks_available"
        ),
        CheckConstraint(
            "reserved_quantity >= 0", name="ck_inventory_stocks_reserved"
        ),
        {"comment": "商品库存表（本地 Fake 实现）"},
    )


class InventoryReservation(Base):
    """库存预留记录。"""

    __tablename__ = "inventory_reservations"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="预留记录唯一 ID",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    product_id: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="商品编号"
    )
    quantity: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="预留数量"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'reserved'"),
        comment="预留状态：reserved、released",
    )
    business_type: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="业务类型"
    )
    business_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="业务单据 ID"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="创建时间",
    )
    released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="释放时间"
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_inventory_reservations_tenant"
        ),
        # 一个业务单据对同一商品只允许一条预留记录：Worker 重试不会重复扣减。
        UniqueConstraint(
            "tenant_id",
            "business_type",
            "business_id",
            "product_id",
            name="uq_inventory_reservations_business_product",
        ),
        Index("ix_inventory_reservations_business", "tenant_id", "business_id"),
        CheckConstraint(
            f"status IN ({_sql_in(ReservationStatus)})",
            name="ck_inventory_reservations_status",
        ),
        CheckConstraint("quantity > 0", name="ck_inventory_reservations_quantity"),
        {"comment": "换货库存预留记录，用于幂等预留与释放"},
    )
