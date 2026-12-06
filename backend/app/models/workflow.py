"""售后业务 Workflow：把退款 / 换货 / 投诉的推进进度持久化到数据库。

每一步的推进条件都从数据库重新读取，因此 Worker 重启后可以直接按状态恢复，
不依赖 Python 内存中的执行栈。
"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    BigInteger,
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


class BusinessType(StrEnum):
    """售后业务类型。"""

    REFUND = "refund"
    EXCHANGE = "exchange"
    COMPLAINT = "complaint"


class WorkflowStatus(StrEnum):
    """Workflow 状态。"""

    PENDING = "pending"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class WorkflowStep(StrEnum):
    """Workflow 关键步骤。每一步都必须能从数据库状态重新进入。"""

    CREATED = "created"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVAL_STALE = "approval_stale"
    EXECUTING_EXTERNAL = "executing_external"
    RESERVING_INVENTORY = "reserving_inventory"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_WORKFLOW_STATUSES = frozenset(
    {
        WorkflowStatus.SUCCEEDED,
        WorkflowStatus.FAILED,
        WorkflowStatus.CANCELLED,
    }
)


def _sql_in(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


class AfterSalesWorkflow(Base):
    """售后业务 Workflow 表。

    lease_owner / lease_expires_at / fencing_token 沿用第十一章的租约思路：
    只有持有当前 fencing_token 的 Worker 才能写回，避免旧 Worker 覆盖新进度。
    """

    __tablename__ = "after_sales_workflows"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="Workflow 唯一 ID（workflow_id）",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    business_type: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="业务类型：refund、exchange、complaint"
    )
    business_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="业务单据 ID"
    )
    current_step: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        server_default=text("'created'"),
        comment="当前步骤",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'pending'"),
        comment="Workflow 状态",
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), comment="业务版本号"
    )
    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), comment="已重试次数"
    )
    last_error: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="失败原因安全摘要，不保存堆栈与敏感数据"
    )
    idempotency_key: Mapped[str] = mapped_column(
        String(80), nullable=False, comment="Workflow 幂等标识，租户内唯一"
    )
    lease_owner: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="当前持有租约的 Worker 标识"
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="租约过期时间"
    )
    fencing_token: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        server_default=text("0"),
        comment="fencing token，重新认领时递增",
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
            ["tenant_id"], ["tenants.id"], name="fk_workflows_tenant"
        ),
        UniqueConstraint(
            "tenant_id",
            "business_type",
            "business_id",
            name="uq_workflows_business",
        ),
        UniqueConstraint(
            "tenant_id", "idempotency_key", name="uq_workflows_tenant_idempotency"
        ),
        Index("ix_workflows_dispatch", "status", "current_step", "updated_at"),
        Index("ix_workflows_tenant", "tenant_id", "business_type", "created_at"),
        CheckConstraint(
            f"business_type IN ({_sql_in(BusinessType)})",
            name="ck_workflows_business_type",
        ),
        CheckConstraint(
            f"status IN ({_sql_in(WorkflowStatus)})", name="ck_workflows_status"
        ),
        CheckConstraint(
            f"current_step IN ({_sql_in(WorkflowStep)})", name="ck_workflows_step"
        ),
        CheckConstraint("retry_count >= 0", name="ck_workflows_retry_non_negative"),
        CheckConstraint("version >= 1", name="ck_workflows_version_positive"),
        {"comment": "售后业务 Workflow，记录可恢复的推进进度"},
    )
