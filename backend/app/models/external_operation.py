"""外部操作（支付 / 退款出款等）的持久化记录。

关键约束：
1. provider_idempotency_key 在租户内稳定且唯一：重试永远复用同一个键；
2. 请求超时不能直接判定失败，必须落成 UNKNOWN，等待查询或对账；
3. 只有确认外部未成功且允许安全重试时才重新执行。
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
from sqlalchemy.dialects.postgresql import JSONB, UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ExternalOperationStatus(StrEnum):
    """外部操作状态。"""

    PENDING = "pending"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    # 结果未知：禁止直接重试，必须通过对账确认。
    UNKNOWN = "unknown"


OPERATION_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    ExternalOperationStatus.PENDING: frozenset(
        {ExternalOperationStatus.PROCESSING, ExternalOperationStatus.UNKNOWN}
    ),
    ExternalOperationStatus.PROCESSING: frozenset(
        {
            ExternalOperationStatus.SUCCEEDED,
            ExternalOperationStatus.FAILED,
            ExternalOperationStatus.UNKNOWN,
        }
    ),
    # 只有对账确认未成功之后，才允许回到 PENDING 重新执行。
    ExternalOperationStatus.UNKNOWN: frozenset(
        {
            ExternalOperationStatus.SUCCEEDED,
            ExternalOperationStatus.FAILED,
            ExternalOperationStatus.PENDING,
        }
    ),
    ExternalOperationStatus.SUCCEEDED: frozenset(),
    ExternalOperationStatus.FAILED: frozenset(),
}


def _sql_in(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


class ExternalOperation(Base):
    """外部供应商操作记录。"""

    __tablename__ = "external_operations"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="外部操作唯一 ID（operation_id）",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    provider: Mapped[str] = mapped_column(
        String(50), nullable=False, comment="供应商标识，例如 fake-pay"
    )
    operation_type: Mapped[str] = mapped_column(
        String(50), nullable=False, comment="操作类型，例如 refund"
    )
    business_type: Mapped[str] = mapped_column(
        String(30), nullable=False, comment="业务类型，例如 refund"
    )
    business_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="业务单据 ID"
    )
    provider_idempotency_key: Mapped[str] = mapped_column(
        String(120), nullable=False, comment="稳定的供应商幂等键"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'pending'"),
        comment="外部操作状态",
    )
    provider_reference: Mapped[str | None] = mapped_column(
        String(120), nullable=True, comment="供应商侧单号"
    )
    request_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, comment="请求安全快照，不含敏感凭据"
    )
    result_snapshot: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, comment="响应安全快照"
    )
    last_error: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="最近一次错误安全摘要"
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), comment="已尝试次数"
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="下次允许重试时间"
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
            ["tenant_id"], ["tenants.id"], name="fk_external_operations_tenant"
        ),
        # 稳定的供应商幂等键：同一租户 + 供应商 + 键 只会有一条外部操作。
        UniqueConstraint(
            "tenant_id",
            "provider",
            "provider_idempotency_key",
            name="uq_external_operations_provider_key",
        ),
        Index(
            "ix_external_operations_business",
            "tenant_id",
            "business_type",
            "business_id",
        ),
        Index("ix_external_operations_status", "status", "next_retry_at"),
        CheckConstraint(
            f"status IN ({_sql_in(ExternalOperationStatus)})",
            name="ck_external_operations_status",
        ),
        CheckConstraint(
            "attempt_count >= 0", name="ck_external_operations_attempt_non_negative"
        ),
        {"comment": "外部供应商操作记录，用于幂等重试与对账"},
    )


class OutboxStatus(StrEnum):
    """Outbox 事件投递状态。"""

    PENDING = "pending"
    PUBLISHED = "published"
    FAILED = "failed"


class OutboxEvent(Base):
    """事务性 Outbox：业务事务内写入，由 Worker 可靠投递。

    logical_key 与 RunEvent.logical_event_key 对齐，保证重复投递不会
    产生重复的逻辑事件。
    """

    __tablename__ = "outbox_events"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="Outbox 事件唯一 ID（event_id）",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    aggregate_type: Mapped[str] = mapped_column(
        String(40), nullable=False, comment="聚合类型，例如 refund"
    )
    aggregate_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="聚合 ID"
    )
    event_type: Mapped[str] = mapped_column(
        String(60), nullable=False, comment="业务事件类型"
    )
    logical_key: Mapped[str] = mapped_column(
        String(120), nullable=False, comment="逻辑事件标识，跨重复投递稳定"
    )
    payload: Mapped[dict] = mapped_column(
        JSONB, nullable=False, comment="事件负载，含 run_id 等投递所需字段"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'pending'"),
        comment="投递状态：pending、published、failed",
    )
    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), comment="已投递尝试次数"
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="下次允许投递时间"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="创建时间",
    )
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="投递完成时间"
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_outbox_events_tenant"
        ),
        UniqueConstraint(
            "tenant_id",
            "aggregate_type",
            "aggregate_id",
            "event_type",
            "logical_key",
            name="uq_outbox_logical_event",
        ),
        Index("ix_outbox_pending", "status", "next_retry_at", "created_at"),
        CheckConstraint(
            f"status IN ({_sql_in(OutboxStatus)})", name="ck_outbox_events_status"
        ),
        CheckConstraint(
            "retry_count >= 0", name="ck_outbox_events_retry_non_negative"
        ),
        {"comment": "事务性 Outbox 事件表"},
    )
