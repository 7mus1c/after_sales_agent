"""换货单模型与状态机。

换货需要先预留库存再创建换货单；库存预留通过
inventory_reservations 的唯一约束保证幂等，Worker 重试不会重复扣减。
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


class ExchangeStatus(StrEnum):
    """换货单状态。"""

    PENDING = "pending"
    AWAITING_APPROVAL = "awaiting_approval"
    RESERVED = "reserved"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


EXCHANGE_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    ExchangeStatus.PENDING: frozenset(
        {
            ExchangeStatus.AWAITING_APPROVAL,
            ExchangeStatus.RESERVED,
            ExchangeStatus.CANCELLED,
        }
    ),
    ExchangeStatus.AWAITING_APPROVAL: frozenset(
        {ExchangeStatus.RESERVED, ExchangeStatus.CANCELLED}
    ),
    ExchangeStatus.RESERVED: frozenset(
        {ExchangeStatus.PROCESSING, ExchangeStatus.CANCELLED}
    ),
    ExchangeStatus.PROCESSING: frozenset(
        {ExchangeStatus.SUCCEEDED, ExchangeStatus.FAILED, ExchangeStatus.UNKNOWN}
    ),
    ExchangeStatus.UNKNOWN: frozenset(
        {ExchangeStatus.SUCCEEDED, ExchangeStatus.FAILED, ExchangeStatus.PROCESSING}
    ),
    ExchangeStatus.SUCCEEDED: frozenset(),
    ExchangeStatus.FAILED: frozenset(),
    ExchangeStatus.CANCELLED: frozenset(),
}


def _sql_in(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


class Exchange(Base):
    """换货单。"""

    __tablename__ = "exchanges"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="换货单唯一 ID（exchange_id）",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    order_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="关联订单 ID"
    )
    user_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="发起换货的客户用户 ID"
    )
    order_item_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True), nullable=True, comment="原订单商品行 ID"
    )
    original_product_id: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="原商品编号"
    )
    original_sku: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="原商品 SKU"
    )
    target_product_id: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="目标商品编号"
    )
    target_sku: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="目标商品 SKU"
    )
    quantity: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="换货数量"
    )
    reason: Mapped[str] = mapped_column(
        String(1000), nullable=False, comment="换货原因"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'pending'"),
        comment="换货状态",
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), comment="业务版本号"
    )
    idempotency_key: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="客户端幂等键"
    )
    request_fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="请求内容指纹"
    )
    inventory_reservation_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True), nullable=True, comment="库存预留记录 ID"
    )
    approval_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True), nullable=True, comment="关联的审批单 ID"
    )
    last_error: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="失败原因安全摘要"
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
        ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name="fk_exchanges_order",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["order_item_id"],
            ["order_items.id"],
            name="fk_exchanges_order_item",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
            name="fk_exchanges_user_tenant",
        ),
        UniqueConstraint(
            "tenant_id", "idempotency_key", name="uq_exchanges_tenant_idempotency"
        ),
        Index("ix_exchanges_tenant_status", "tenant_id", "status", "created_at"),
        Index("ix_exchanges_order", "order_id", "status"),
        CheckConstraint(
            f"status IN ({_sql_in(ExchangeStatus)})", name="ck_exchanges_status"
        ),
        CheckConstraint("quantity > 0", name="ck_exchanges_quantity_positive"),
        CheckConstraint("version >= 1", name="ck_exchanges_version_positive"),
        {"comment": "换货申请表"},
    )
