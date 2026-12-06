"""退款单模型与状态机。

金额使用 Numeric(18, 2) 存 Decimal；退款单与订单的累计退款金额
由数据库约束和行锁共同保护，避免并发超退。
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


class RefundStatus(StrEnum):
    """退款单状态。"""

    PENDING = "pending"
    AWAITING_APPROVAL = "awaiting_approval"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    # 外部支付结果未知：既不能当成功，也不能当失败重试，必须先对账。
    UNKNOWN = "unknown"
    CANCELLED = "cancelled"


# 合法状态迁移：只允许这里声明的边，其他迁移一律拒绝。
REFUND_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    RefundStatus.PENDING: frozenset(
        {RefundStatus.AWAITING_APPROVAL, RefundStatus.CANCELLED}
    ),
    RefundStatus.AWAITING_APPROVAL: frozenset(
        {RefundStatus.PROCESSING, RefundStatus.CANCELLED}
    ),
    RefundStatus.PROCESSING: frozenset(
        {RefundStatus.SUCCEEDED, RefundStatus.FAILED, RefundStatus.UNKNOWN}
    ),
    # UNKNOWN 只能通过对账回到确定的终态，或在对账确认未成功后重新执行。
    RefundStatus.UNKNOWN: frozenset(
        {RefundStatus.SUCCEEDED, RefundStatus.FAILED, RefundStatus.PROCESSING}
    ),
    RefundStatus.SUCCEEDED: frozenset(),
    RefundStatus.FAILED: frozenset(),
    RefundStatus.CANCELLED: frozenset(),
}


def _sql_in(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


class Refund(Base):
    """退款单。同一租户内 idempotency_key 唯一，保证重复提交只生成一单。"""

    __tablename__ = "refunds"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="退款单唯一 ID（refund_id）",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    order_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="关联订单 ID"
    )
    user_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="发起退款的客户用户 ID"
    )
    amount: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), nullable=False, comment="退款金额，Decimal 精确存储"
    )
    currency: Mapped[str] = mapped_column(
        String(3), nullable=False, server_default=text("'CNY'"), comment="币种"
    )
    reason: Mapped[str] = mapped_column(
        String(1000), nullable=False, comment="退款原因"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'pending'"),
        comment="退款状态",
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("1"),
        comment="业务版本号，审批快照校验使用",
    )
    idempotency_key: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="客户端幂等键"
    )
    request_fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="请求内容指纹，幂等键复用时校验一致性"
    )
    approval_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True), nullable=True, comment="关联的审批单 ID"
    )
    external_operation_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True), nullable=True, comment="关联的外部操作 ID"
    )
    failure_code: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="失败原因代码"
    )
    last_error: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="失败原因安全摘要"
    )
    refunded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="退款成功时间"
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
            ["order_id"], ["orders.id"], name="fk_refunds_order", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
            name="fk_refunds_user_tenant",
        ),
        UniqueConstraint(
            "tenant_id", "idempotency_key", name="uq_refunds_tenant_idempotency"
        ),
        Index("ix_refunds_tenant_status", "tenant_id", "status", "created_at"),
        Index("ix_refunds_order", "order_id", "status"),
        CheckConstraint(
            f"status IN ({_sql_in(RefundStatus)})", name="ck_refunds_status"
        ),
        CheckConstraint("amount > 0", name="ck_refunds_amount_positive"),
        CheckConstraint("version >= 1", name="ck_refunds_version_positive"),
        CheckConstraint(
            "(status IN ('succeeded') AND refunded_at IS NOT NULL) "
            "OR (status <> 'succeeded')",
            name="ck_refunds_succeeded_at",
        ),
        {"comment": "退款申请表"},
    )
