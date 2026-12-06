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
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class RecoveryTaskStatus(StrEnum):
    """审批通过后的恢复任务状态。"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def _sql_in(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


class RecoveryTask(Base):
    """把已决策的审批重新送回 Worker 执行的恢复任务。

    通过 PostgreSQL 行锁（FOR UPDATE SKIP LOCKED）认领，租约过期后允许
    其他 Worker 重新认领；每次认领递增 fencing_token，旧 Worker 无法
    用过期租约写回结果。
    """

    __tablename__ = "recovery_tasks"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="恢复任务唯一 ID",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    run_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="需要恢复的 Run ID"
    )
    approval_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="触发恢复的审批单 ID"
    )
    attempt: Mapped[int] = mapped_column(nullable=False, comment="Run 的执行尝试编号")
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'pending'"),
        comment="任务状态：pending、running、completed、failed、cancelled",
    )
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("clock_timestamp()"),
        comment="最早可被认领的时间",
    )
    lease_owner: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="当前持有租约的 Worker 标识"
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="当前租约到期时间"
    )
    fencing_token: Mapped[int] = mapped_column(
        server_default=text("0"),
        nullable=False,
        comment="每次认领递增的栅栏令牌，旧 Worker 不能凭过期租约写回",
    )
    attempts: Mapped[int] = mapped_column(
        server_default=text("0"), nullable=False, comment="已被认领的次数"
    )
    last_error: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="最近一次恢复失败的原因"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("clock_timestamp()"),
        comment="任务创建时间",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("clock_timestamp()"),
        comment="任务最后更新时间",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id"],
            ["agent_runs.id"],
            name="fk_recovery_tasks_run",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["approval_id"],
            ["approvals.id"],
            name="fk_recovery_tasks_approval",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_recovery_tasks_tenant"
        ),
        # 同一个审批单不能产生多条恢复任务。
        UniqueConstraint("approval_id", name="uq_recovery_tasks_approval"),
        # 认领扫描：pending 或租约已过期的 running。
        Index(
            "ix_recovery_tasks_claim",
            "available_at",
            "id",
            postgresql_where=text(
                "status = 'pending' OR (status = 'running' "
                "AND lease_expires_at IS NOT NULL)"
            ),
        ),
        Index("ix_recovery_tasks_run", "run_id", "status"),
        CheckConstraint(
            f"status IN ({_sql_in(RecoveryTaskStatus)})",
            name="ck_recovery_tasks_status",
        ),
        # running 必须有完整租约信息，其余状态不允许残留租约。
        CheckConstraint(
            "(status = 'running' AND lease_owner IS NOT NULL "
            "AND lease_expires_at IS NOT NULL) "
            "OR (status <> 'running' AND lease_owner IS NULL "
            "AND lease_expires_at IS NULL)",
            name="ck_recovery_tasks_lease",
        ),
        CheckConstraint("fencing_token >= 0", name="ck_recovery_tasks_fencing_token"),
        CheckConstraint("attempts >= 0", name="ck_recovery_tasks_attempts"),
        {"comment": "审批决策后的 Graph 恢复任务，支持租约与 fencing token"},
    )
