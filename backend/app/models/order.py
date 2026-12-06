"""订单与订单商品模型。

金额统一使用 Numeric(18, 2) 存 Decimal，禁止浮点数；
订单的退款累计金额由数据库 CHECK 约束兜底，避免超退。
"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class OrderStatus(StrEnum):
    """订单状态。"""

    PAID = "paid"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


# 允许发起退款的订单状态：已支付、已发货、已签收、已完成。
REFUNDABLE_ORDER_STATUSES = frozenset(
    {
        OrderStatus.PAID,
        OrderStatus.SHIPPED,
        OrderStatus.DELIVERED,
        OrderStatus.COMPLETED,
    }
)


def _sql_in(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


class Order(Base):
    """订单主表。"""

    __tablename__ = "orders"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="订单唯一 ID",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    user_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="下单客户用户 ID"
    )
    order_no: Mapped[str] = mapped_column(
        String(40), nullable=False, comment="业务订单号，租户内唯一"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'paid'"),
        comment="订单状态：paid、shipped、delivered、completed、cancelled",
    )
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, server_default=text("'CNY'"), comment="币种"
    )
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, comment="订单总金额，Decimal 精确存储"
    )
    refunded_amount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2),
        nullable=False,
        server_default=text("0"),
        comment="已退款累计金额",
    )
    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="支付时间"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="创建时间",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="最后更新时间",
    )

    __table_args__ = (
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_orders_tenant"),
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
            name="fk_orders_user_tenant",
        ),
        UniqueConstraint("tenant_id", "order_no", name="uq_orders_tenant_order_no"),
        Index("ix_orders_tenant_user", "tenant_id", "user_id", "created_at"),
        CheckConstraint(
            f"status IN ({_sql_in(OrderStatus)})", name="ck_orders_status"
        ),
        CheckConstraint("total_amount > 0", name="ck_orders_total_amount_positive"),
        CheckConstraint(
            "refunded_amount >= 0 AND refunded_amount <= total_amount",
            name="ck_orders_refunded_amount_range",
        ),
        {"comment": "售后订单表"},
    )


class OrderItem(Base):
    """订单商品明细。"""

    __tablename__ = "order_items"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="订单商品行唯一 ID",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    order_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属订单 ID"
    )
    product_id: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="商品编号"
    )
    sku: Mapped[str] = mapped_column(String(64), nullable=False, comment="商品 SKU")
    name: Mapped[str] = mapped_column(String(200), nullable=False, comment="商品名称")
    quantity: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="购买数量"
    )
    unit_price: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, comment="单价"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="创建时间",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["order_id"], ["orders.id"], name="fk_order_items_order", ondelete="CASCADE"
        ),
        UniqueConstraint("order_id", "sku", name="uq_order_items_order_sku"),
        Index("ix_order_items_order", "order_id"),
        CheckConstraint("quantity > 0", name="ck_order_items_quantity_positive"),
        CheckConstraint("unit_price >= 0", name="ck_order_items_price_non_negative"),
        {"comment": "订单商品明细表"},
    )
