"""模型调用级持久化统计。

LangChain/LangGraph 的模型调用事件（on_chat_model_start / on_chat_model_end /
on_chat_model_error）在 Worker 执行期间写入本表：

- 一次 Attempt 可以有多次模型调用，按 LangChain 的模型运行 ID（call_id）唯一；
- Provider 没有返回 usage_metadata 时 token 三列保持 NULL，表示 unavailable，
  绝不用字符数估算或写 0；
- 仅保存模型名、节点名、状态、起止时间与 token，不保存 Prompt 与消息原文。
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
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ModelCallStatus(StrEnum):
    """一次模型调用的状态。running 表示没有观察到结束事件（可能崩溃）。"""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


def _sql_in(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


class ModelCall(Base):
    """一次模型调用的真实耗时与 token 统计记录。"""

    __tablename__ = "model_calls"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="模型调用记录唯一 ID",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    run_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属 Run ID"
    )
    attempt: Mapped[int] = mapped_column(nullable=False, comment="所属执行尝试编号")
    call_id: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        comment="LangChain 模型运行 ID，用于同一调用事件的幂等去重",
    )
    model_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="模型标识；Provider 未提供时为空"
    )
    node_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="发起模型调用的 LangGraph 节点名"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'running'"),
        comment="调用状态：running、succeeded、failed",
    )
    # 三列要么全为空（Provider 未返回用量，unavailable），要么全为真实值。
    input_tokens: Mapped[int | None] = mapped_column(
        nullable=True, comment="输入 Token；Provider 未返回时为 NULL"
    )
    output_tokens: Mapped[int | None] = mapped_column(
        nullable=True, comment="输出 Token；Provider 未返回时为 NULL"
    )
    total_tokens: Mapped[int | None] = mapped_column(
        nullable=True, comment="总 Token；Provider 未返回时为 NULL"
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="调用开始时间；没有观察到开始事件时为空（耗时为 incomplete）",
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="调用结束时间"
    )
    error_type: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="模型异常类型；仅 failed 有值"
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
            name="fk_model_calls_run",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_model_calls_tenant"
        ),
        # 同一次 Attempt 中的同一个模型调用事件只能写入一次。
        UniqueConstraint(
            "run_id", "attempt", "call_id", name="uq_model_calls_run_attempt_call"
        ),
        # 按 Run + Attempt 查询、按开始时间稳定排序。
        Index(
            "ix_model_calls_run_attempt",
            "run_id",
            "attempt",
            "started_at",
            "id",
        ),
        Index("ix_model_calls_tenant", "tenant_id", "created_at"),
        CheckConstraint(
            f"status IN ({_sql_in(ModelCallStatus)})",
            name="ck_model_calls_status",
        ),
        # 状态与结束时间一致：running 不允许有结束时间，终态必须有结束时间。
        CheckConstraint(
            "(status = 'running' AND finished_at IS NULL) "
            "OR (status IN ('succeeded', 'failed') AND finished_at IS NOT NULL)",
            name="ck_model_calls_state_consistency",
        ),
        # Token 三列同时为空或同时有值，且不允许负数。
        CheckConstraint(
            "(input_tokens IS NULL AND output_tokens IS NULL "
            "AND total_tokens IS NULL) "
            "OR (input_tokens IS NOT NULL AND output_tokens IS NOT NULL "
            "AND total_tokens IS NOT NULL "
            "AND input_tokens >= 0 AND output_tokens >= 0 AND total_tokens >= 0)",
            name="ck_model_calls_token_consistency",
        ),
        {"comment": "模型调用级 token 与耗时统计表"},
    )
