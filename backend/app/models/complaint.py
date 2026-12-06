"""投诉模型与升级审计。

投诉等级变化必须留下审计行：记录操作者、原因、原等级和新等级。
"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ComplaintLevel(StrEnum):
    """投诉等级，从低到高。"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ComplaintStatus(StrEnum):
    """投诉处理状态。"""

    OPEN = "open"
    ASSIGNED = "assigned"
    PROCESSING = "processing"
    RESOLVED = "resolved"


COMPLAINT_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    ComplaintStatus.OPEN: frozenset(
        {ComplaintStatus.ASSIGNED, ComplaintStatus.PROCESSING, ComplaintStatus.RESOLVED}
    ),
    ComplaintStatus.ASSIGNED: frozenset(
        {ComplaintStatus.PROCESSING, ComplaintStatus.RESOLVED}
    ),
    ComplaintStatus.PROCESSING: frozenset({ComplaintStatus.RESOLVED}),
    ComplaintStatus.RESOLVED: frozenset(),
}


class ComplaintActionType(StrEnum):
    """投诉操作审计类型。"""

    CREATED = "created"
    ESCALATED = "escalated"
    ASSIGNED = "assigned"
    STATUS_CHANGED = "status_changed"


def _sql_in(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


class Complaint(Base):
    """投诉主表。"""

    __tablename__ = "complaints"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="投诉唯一 ID",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    order_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True), nullable=True, comment="关联订单 ID，可选"
    )
    ticket_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True), nullable=True, comment="关联工单 ID，可选"
    )
    created_by: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="投诉创建人用户 ID"
    )
    assignee_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True), nullable=True, comment="当前处理人用户 ID"
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False, comment="投诉标题")
    description: Mapped[str] = mapped_column(
        Text, nullable=False, comment="投诉详细描述"
    )
    level: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'medium'"),
        comment="投诉等级：low、medium、high、critical",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'open'"),
        comment="处理状态：open、assigned、processing、resolved",
    )
    escalation_reason: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="最近一次升级原因"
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
            name="fk_complaints_order",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["ticket_id"],
            ["tickets.id"],
            name="fk_complaints_ticket",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "created_by"],
            ["users.tenant_id", "users.id"],
            name="fk_complaints_creator_tenant",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "assignee_id"],
            ["users.tenant_id", "users.id"],
            name="fk_complaints_assignee_tenant",
        ),
        Index("ix_complaints_tenant_status", "tenant_id", "status", "created_at"),
        Index("ix_complaints_order", "order_id"),
        CheckConstraint(
            f"level IN ({_sql_in(ComplaintLevel)})", name="ck_complaints_level"
        ),
        CheckConstraint(
            f"status IN ({_sql_in(ComplaintStatus)})", name="ck_complaints_status"
        ),
        {"comment": "投诉表"},
    )


class ComplaintAction(Base):
    """投诉操作审计：只追加，不修改。"""

    __tablename__ = "complaint_actions"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="审计记录唯一 ID",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    complaint_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属投诉 ID"
    )
    action_type: Mapped[str] = mapped_column(
        String(30), nullable=False, comment="审计类型"
    )
    actor_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="操作人用户 ID"
    )
    reason: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="操作原因"
    )
    from_level: Mapped[str | None] = mapped_column(
        String(20), nullable=True, comment="原投诉等级"
    )
    to_level: Mapped[str | None] = mapped_column(
        String(20), nullable=True, comment="新投诉等级"
    )
    detail: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, comment="附加审计明细"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="记录时间",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["complaint_id"],
            ["complaints.id"],
            name="fk_complaint_actions_complaint",
            ondelete="CASCADE",
        ),
        Index("ix_complaint_actions_complaint", "complaint_id", "created_at"),
        CheckConstraint(
            f"action_type IN ({_sql_in(ComplaintActionType)})",
            name="ck_complaint_actions_type",
        ),
        {"comment": "投诉操作审计表"},
    )
