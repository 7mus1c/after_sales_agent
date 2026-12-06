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
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ApprovalStatus(StrEnum):
    """审批单状态。PENDING 只能成功流转一次。"""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class ApprovalDecision(StrEnum):
    """审批结果，与终态一一对应。"""

    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


def _sql_in(enum: type[StrEnum]) -> str:
    """把枚举成员渲染成 CHECK 约束用的 IN 列表。"""

    return ", ".join(f"'{member.value}'" for member in enum)


class Approval(Base):
    """高风险工具执行前的人工审批单。

    payload_snapshot 保存申请时的工具参数快照，恢复执行时只信任这份快照，
    不接受客户端重新提交的参数。
    """

    __tablename__ = "approvals"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="审批单唯一 ID",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    run_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属 Run ID"
    )
    attempt: Mapped[int] = mapped_column(nullable=False, comment="所属执行尝试编号")
    tool_call_id: Mapped[str] = mapped_column(
        String(128), nullable=False, comment="触发审批的模型 Tool Call ID"
    )
    tool_name: Mapped[str] = mapped_column(
        String(100), nullable=False, comment="需要审批的工具名称"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'pending'"),
        comment="审批状态：pending、approved、rejected、expired、cancelled",
    )
    approval_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        server_default=text("'tool_call'"),
        comment="审批类型，当前为工具调用审批",
    )
    title: Mapped[str] = mapped_column(
        String(200), nullable=False, comment="审批展示标题"
    )
    description: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="审批展示说明"
    )
    payload_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, comment="申请时的工具参数快照，恢复执行只信任这份快照"
    )
    requested_by: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="发起 Run 的申请人用户 ID"
    )
    decided_by: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True), nullable=True, comment="做出决定的审批人用户 ID"
    )
    decision: Mapped[str | None] = mapped_column(
        String(20), nullable=True, comment="审批结果：approved、rejected、expired、cancelled"
    )
    rejection_reason: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="拒绝原因"
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, comment="审批过期时间"
    )
    decided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="审批决定时间"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="审批创建时间",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
        comment="审批最后更新时间",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id"],
            ["agent_runs.id"],
            name="fk_approvals_run",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_approvals_tenant"
        ),
        # 申请人和审批人都必须属于审批单所在租户。
        ForeignKeyConstraint(
            ["tenant_id", "requested_by"],
            ["users.tenant_id", "users.id"],
            name="fk_approvals_requested_by_tenant",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "decided_by"],
            ["users.tenant_id", "users.id"],
            name="fk_approvals_decided_by_tenant",
        ),
        # 同一次执行中的同一个 tool_call_id 只能创建一条审批。
        UniqueConstraint(
            "run_id",
            "attempt",
            "tool_call_id",
            name="uq_approvals_run_attempt_tool_call",
        ),
        # 一个 Run 可以有多条审批，按 Run 查询需要索引。
        Index("ix_approvals_run", "run_id", "attempt", "created_at"),
        # 审批列表按租户和状态过滤。
        Index("ix_approvals_tenant_status", "tenant_id", "status", "created_at"),
        # 过期扫描只关心 pending 的行。
        Index(
            "ix_approvals_pending_expiry",
            "expires_at",
            postgresql_where=text("status = 'pending'"),
        ),
        CheckConstraint(
            f"status IN ({_sql_in(ApprovalStatus)})", name="ck_approvals_status"
        ),
        CheckConstraint(
            "decision IS NULL "
            f"OR decision IN ({_sql_in(ApprovalDecision)})",
            name="ck_approvals_decision",
        ),
        # 状态与决定、决定人与决定时间必须一致，避免出现“已通过但没有决定人”的行。
        CheckConstraint(
            "(status = 'pending' AND decision IS NULL AND decided_by IS NULL "
            "AND decided_at IS NULL AND rejection_reason IS NULL) "
            "OR (status = 'approved' AND decision = 'approved' "
            "AND decided_by IS NOT NULL AND decided_at IS NOT NULL) "
            "OR (status = 'rejected' AND decision = 'rejected' "
            "AND decided_by IS NOT NULL AND decided_at IS NOT NULL) "
            "OR (status = 'expired' AND decision = 'expired' "
            "AND decided_at IS NOT NULL) "
            "OR (status = 'cancelled' AND decision = 'cancelled' "
            "AND decided_at IS NOT NULL)",
            name="ck_approvals_state_consistency",
        ),
        {"comment": "高风险工具执行前的人工审批单"},
    )
