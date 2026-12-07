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
    """恢复任务状态。"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RecoveryTaskKind(StrEnum):
    """恢复任务来源：人工审批决策，或普通 Worker 崩溃后的执行权接管。"""

    APPROVAL = "approval"
    CRASH = "crash"


def _sql_in(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


class RecoveryTask(Base):
    """统一恢复任务：人工审批决策恢复，或普通 Worker 崩溃后的 Checkpoint 恢复。

    通过 PostgreSQL 行锁（FOR UPDATE SKIP LOCKED）认领，租约过期后允许
    其他 Worker 重新认领；每次认领递增 fencing_token，旧 Worker 无法
    用过期租约写回结果。

    kind='approval' 的任务必须关联审批单（approval_id 非空）；
    kind='crash' 的任务由执行超时扫描创建，没有审批单，同一个 Run 的同一次
    attempt 只允许存在一条。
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
    approval_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        nullable=True,
        comment="触发恢复的审批单 ID；普通执行恢复为 NULL",
    )
    kind: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'approval'"),
        comment="恢复任务来源：approval（审批决策）或 crash（Worker 崩溃接管）",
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
        # 同一个 Run 的同一次 attempt 只允许一条普通执行恢复任务；
        # 审批恢复按 approval_id 唯一，两者互不冲突。
        Index(
            "uq_recovery_tasks_run_attempt_crash",
            "run_id",
            "attempt",
            unique=True,
            postgresql_where=text("kind = 'crash'"),
        ),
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
        CheckConstraint(
            f"kind IN ({_sql_in(RecoveryTaskKind)})",
            name="ck_recovery_tasks_kind",
        ),
        # 审批恢复必须有关联审批单；普通执行恢复必须没有审批单。
        CheckConstraint(
            "(kind = 'approval' AND approval_id IS NOT NULL) "
            "OR (kind = 'crash' AND approval_id IS NULL)",
            name="ck_recovery_tasks_kind_reference",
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
        {"comment": "审批决策或 Worker 崩溃后的 Graph 恢复任务，支持租约与 fencing token"},
    )
