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
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class AgentRunStatus(StrEnum):
    """业务任务的状态，由 API 和 Worker 共同使用。"""

    QUEUED = "queued"
    RUNNING = "running"
    # 恢复中：Worker 崩溃/超时后执行权已被撤销，等待新 Worker 从 Checkpoint 继续。
    # 不是终态，不占用执行截止时间，也不再接受旧 Worker 的写回。
    RECOVERING = "recovering"
    # 等待人工审批：不是终态，不占用 Worker，也不保留执行截止时间。
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AgentRun(Base):
    """一次后台任务对应的数据库记录，保存请求和最近一次执行结果。"""

    __tablename__ = "agent_runs"

    id: Mapped[UUID] = mapped_column(
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="Run 唯一 ID，对外返回为 run_id",
    )
    tenant_id: Mapped[UUID] = mapped_column(comment="任务所属租户 ID")
    user_id: Mapped[UUID] = mapped_column(comment="发起任务的用户 ID")
    message: Mapped[str] = mapped_column(
        String(5000), comment="提交给 Agent 的原始消息"
    )
    idempotency_key: Mapped[str | None] = mapped_column(
        String(128), comment="客户端提交的可选幂等键，用于识别同一用户的重复请求"
    )
    status: Mapped[str] = mapped_column(
        String(30),
        server_default="queued",
        comment=(
            "任务状态，可选值为 queued、running、recovering、waiting_approval、"
            "completed、failed、cancelled"
        ),
    )
    attempt: Mapped[int] = mapped_column(
        server_default=text("0"), comment="执行尝试编号，首次排队为 0，每次领取加一"
    )
    execution_token: Mapped[int] = mapped_column(
        server_default=text("0"),
        nullable=False,
        comment=(
            "本次执行权令牌：Worker 领取或超时接管时递增；"
            "旧 Worker 的 Run 写回与工具业务写入必须匹配当前令牌"
        ),
    )
    thread_id: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        unique=True,
        server_default=text("('run-' || gen_random_uuid())"),
        comment=(
            "LangGraph Checkpoint 使用的稳定线程 ID，由服务端生成；"
            "实际执行线程在 Run ID 基础上拼接 attempt"
        ),
    )
    ticket_id: Mapped[UUID | None] = mapped_column(
        comment="执行成功时确认的唯一关联工单 ID，无法确定时为空"
    )
    result: Mapped[str | None] = mapped_column(Text, comment="执行成功后的最终回答")
    # 知识库引用：由后端在检索时写入，模型无法伪造 document_id/chunk_id。
    citations: Mapped[list[dict] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="Agent 回答引用的知识片段（后端根据真实检索结果生成）",
    )
    error: Mapped[str | None] = mapped_column(Text, comment="本次尝试的失败原因")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), comment="首次提交任务的时间"
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="本次执行尝试被 Worker 领取的时间"
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="本次执行完成、失败或任务取消的时间"
    )
    deadline_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="本次执行尝试的截止时间，用于判定超时"
    )
    trace_parent: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        comment=(
            "创建该 Run 的 API 请求 W3C traceparent；"
            "Worker 领取后据此把执行 Span 关联到同一 Trace"
        ),
    )
    trace_state: Mapped[str | None] = mapped_column(
        String(512),
        nullable=True,
        comment="W3C tracestate，可为空；与 traceparent 一起持久化",
    )

    __table_args__ = (
        # 复合外键要求发起人确实属于记录里的租户。
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
            name="fk_agent_runs_user_tenant",
        ),
        # 状态只能是枚举里的取值。
        CheckConstraint(
            f"status IN ({', '.join(repr(member.value) for member in AgentRunStatus)})",
            name="ck_agent_runs_status",
        ),
        # 同一租户下同一用户同一幂等键只能提交一次请求。
        UniqueConstraint(
            "tenant_id",
            "user_id",
            "idempotency_key",
            name="uq_agent_runs_idempotency_key",
        ),
        # 领取操作只扫描排队中的记录，已结束的 Run 不占这个索引。
        Index(
            "ix_agent_runs_queue",
            "created_at",
            "id",
            postgresql_where=text("status = 'queued'"),
        ),
        Index("ix_agent_runs_owner", "tenant_id", "user_id", "created_at", "id"),
        Index(
            "ix_agent_runs_deadline",
            "deadline_at",
            postgresql_where=text("status = 'running'"),
        ),
        {"comment": "Agent 后台任务表，保存请求、执行状态和最近一次执行结果"},
    )
