from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ToolExecutionStatus(StrEnum):
    """一次有副作用工具调用的持久化状态。"""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


def _sql_in(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


class ToolExecution(Base):
    """有副作用的 Tool 执行记录。

    与工具的业务写入放在同一个 PostgreSQL 事务里提交：业务写入成功但记录
    写入失败会整体回滚；相同 tool_call_id 再次执行时直接返回持久化结果。
    """

    __tablename__ = "tool_executions"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="工具执行记录唯一 ID",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    run_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属 Run ID"
    )
    attempt: Mapped[int] = mapped_column(nullable=False, comment="所属执行尝试编号")
    tool_call_id: Mapped[str] = mapped_column(
        String(128), nullable=False, comment="模型 Tool Call ID"
    )
    # 事件流中的 Tool Runnable run_id（RunEvent.tool_id）。
    # 工具执行时由事件流按 tool_call_id 精确登记，用于把持久化执行记录
    # 与时间线上的 Tool 事件一一对应；未能在超时内登记时为空。
    tool_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        nullable=True,
        comment="LangChain Tool Runnable run_id，用于关联时间线 Tool 事件",
    )
    tool_name: Mapped[str] = mapped_column(
        String(100), nullable=False, comment="工具名称"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'running'"),
        comment="执行状态：running、succeeded、failed",
    )
    input_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, comment="工具输入快照"
    )
    output_snapshot: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, comment="工具输出快照，成功时用于幂等回放"
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("clock_timestamp()"),
        comment="开始执行时间",
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="执行结束时间"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="记录创建时间",
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id"],
            ["agent_runs.id"],
            name="fk_tool_executions_run",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_tool_executions_tenant"
        ),
        # 并发重复调用的唯一性由数据库保证。
        UniqueConstraint(
            "run_id",
            "attempt",
            "tool_call_id",
            name="uq_tool_executions_run_attempt_tool_call",
        ),
        Index("ix_tool_executions_run", "run_id", "attempt"),
        # 按 Run + Attempt + Tool Runnable ID 关联时间线事件。
        Index(
            "ix_tool_executions_run_tool_id", "run_id", "attempt", "tool_id"
        ),
        CheckConstraint(
            f"status IN ({_sql_in(ToolExecutionStatus)})",
            name="ck_tool_executions_status",
        ),
        CheckConstraint(
            "(status = 'succeeded' AND output_snapshot IS NOT NULL "
            "AND finished_at IS NOT NULL) "
            "OR (status IN ('running', 'failed'))",
            name="ck_tool_executions_state_consistency",
        ),
        {"comment": "有副作用工具的执行记录，用于事务内幂等与结果回放"},
    )
