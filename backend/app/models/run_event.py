from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.agent_run import AgentRunStatus


class RunEventType(StrEnum):
    """事件的种类。

    status_changed：Run 生命周期状态变更；
    step_*：一次节点执行（LangGraph 节点 run）的生命周期事件；
    tool_*：一次业务工具调用（LangChain Tool Runnable run）的生命周期事件；
    approval_*：人工审批单的生命周期事件；
    knowledge_search_*：一次知识库检索的生命周期事件。
    """

    STATUS_CHANGED = "status_changed"
    STEP_STARTED = "step_started"
    STEP_COMPLETED = "step_completed"
    STEP_FAILED = "step_failed"
    TOOL_STARTED = "tool_started"
    TOOL_COMPLETED = "tool_completed"
    TOOL_FAILED = "tool_failed"
    APPROVAL_REQUESTED = "approval_requested"
    APPROVAL_RESOLVED = "approval_resolved"
    APPROVAL_EXPIRED = "approval_expired"
    APPROVAL_CANCELLED = "approval_cancelled"
    # 知识库检索的生命周期事件：与工具事件分离，前端 Timeline 可单独展示
    # 「开始检索 / 完成（命中 N 条）/ 失败」，但不暴露检索原文。
    KNOWLEDGE_SEARCH_STARTED = "knowledge_search_started"
    KNOWLEDGE_SEARCH_COMPLETED = "knowledge_search_completed"
    KNOWLEDGE_SEARCH_FAILED = "knowledge_search_failed"


def _sql_in(enum: type[StrEnum]) -> str:
    """把枚举成员渲染成 CHECK 约束用的 IN 列表，避免约束里再手抄一份取值。"""

    return ", ".join(f"'{member.value}'" for member in enum)


class RunEvent(Base):
    """Run 的一次状态变更记录。只追加、不覆盖，合起来就是这条 Run 的历史。"""

    __tablename__ = "run_events"

    run_id: Mapped[UUID] = mapped_column(primary_key=True, comment="事件所属的 Run ID")
    seq: Mapped[int] = mapped_column(
        primary_key=True, comment="Run 内的序号，从 1 开始递增"
    )
    event_type: Mapped[str] = mapped_column(
        String(40),
        comment="事件类型：status_changed、step_* 或 tool_*",
    )
    status: Mapped[str | None] = mapped_column(
        String(20),
        nullable=True,
        comment="变更后的 Run 状态；仅 status_changed 事件有值",
    )
    attempt: Mapped[int] = mapped_column(comment="事件所属的执行尝试编号")
    error: Mapped[str | None] = mapped_column(
        Text, comment="失败原因；只有 step_failed / tool_failed / failed 状态事件有值"
    )
    step_id: Mapped[UUID | None] = mapped_column(
        Uuid(),
        nullable=True,
        comment="LangGraph 节点执行事件的 run_id；仅 Step 事件有值",
    )
    step_name: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        comment="节点名称；仅 Step 事件有值",
    )
    tool_id: Mapped[UUID | None] = mapped_column(
        Uuid(),
        nullable=True,
        comment="LangChain Tool Runnable 的 run_id；仅 Tool 事件有值",
    )
    tool_name: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        comment="工具名称；仅 Tool 事件有值",
    )
    success: Mapped[bool | None] = mapped_column(
        Boolean,
        nullable=True,
        comment="工具的业务执行结果；仅 tool_completed 事件可能为 true/false，其余为 NULL",
    )
    error_type: Mapped[str | None] = mapped_column(
        String(100),
        nullable=True,
        comment="工具异常类型；仅 tool_failed 事件有值",
    )
    approval_id: Mapped[UUID | None] = mapped_column(
        Uuid(),
        nullable=True,
        comment="关联的审批单 ID；仅 approval_* 事件有值",
    )
    knowledge_search_id: Mapped[UUID | None] = mapped_column(
        Uuid(),
        nullable=True,
        comment="一次知识库检索的稳定 ID；仅 knowledge_search_* 事件有值",
    )
    hit_count: Mapped[int | None] = mapped_column(
        nullable=True,
        comment="检索命中的切片数量；仅 knowledge_search_completed 事件有值",
    )
    logical_event_key: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        comment="稳定的逻辑事件标识，供 Outbox 重复投递时去重",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.clock_timestamp(),
        comment="事件写入时间",
    )

    __table_args__ = (
        # 事件一定属于某条 Run。Run 被删除时，它的历史一起删除。
        ForeignKeyConstraint(
            ["run_id"],
            ["agent_runs.id"],
            name="fk_run_events_run",
            ondelete="CASCADE",
        ),
        # 同一逻辑事件只能分配一次 seq：重复投递命中唯一约束后直接忽略。
        UniqueConstraint(
            "run_id", "logical_event_key", name="uq_run_events_run_logical_key"
        ),
        # 事件类型和状态必须在枚举里。
        CheckConstraint(
            f"event_type IN ({_sql_in(RunEventType)})", name="ck_run_events_event_type"
        ),
        # 状态必须在 AgentRunStatus 枚举里。
        CheckConstraint(
            f"status IN ({_sql_in(AgentRunStatus)})", name="ck_run_events_status"
        ),
        # 事件结构：每类事件只允许携带自己专属的字段，其余必须为 NULL。
        # - status_changed：必带 status，不得携带 step/tool/approval/knowledge 字段；
        # - step_*：必带 step_id/step_name，status 与 tool/approval/knowledge 字段必须为 NULL；
        # - tool_started：必带 tool_id/tool_name，无 success/error/error_type；
        # - tool_completed：必带 tool_id/tool_name，success 可为 true/false/NULL；
        # - tool_failed：必带 tool_id/tool_name，可带 error_type 与 error；
        # - approval_*：必带 approval_id，status 与 step/tool/knowledge 字段必须为 NULL；
        # - knowledge_search_started：必带 knowledge_search_id，其余专属字段为空；
        # - knowledge_search_completed：必带 knowledge_search_id 与 hit_count；
        # - knowledge_search_failed：必带 knowledge_search_id 与安全 error。
        CheckConstraint(
            "(event_type = 'status_changed' AND status IS NOT NULL "
            "AND step_id IS NULL AND step_name IS NULL "
            "AND tool_id IS NULL AND tool_name IS NULL "
            "AND success IS NULL AND error_type IS NULL "
            "AND approval_id IS NULL "
            "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
            "OR (event_type IN ('step_started', 'step_completed', 'step_failed') "
            "AND status IS NULL AND step_id IS NOT NULL AND step_name IS NOT NULL "
            "AND tool_id IS NULL AND tool_name IS NULL "
            "AND success IS NULL AND error_type IS NULL "
            "AND approval_id IS NULL "
            "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
            "OR (event_type = 'tool_started' "
            "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
            "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
            "AND success IS NULL AND error_type IS NULL AND error IS NULL "
            "AND approval_id IS NULL "
            "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
            "OR (event_type = 'tool_completed' "
            "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
            "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
            "AND error_type IS NULL AND error IS NULL "
            "AND approval_id IS NULL "
            "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
            "OR (event_type = 'tool_failed' "
            "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
            "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
            "AND success IS NULL AND approval_id IS NULL "
            "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
            "OR (event_type IN ('approval_requested', 'approval_resolved', "
            "'approval_expired', 'approval_cancelled') "
            "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
            "AND tool_id IS NULL AND tool_name IS NULL "
            "AND success IS NULL AND error_type IS NULL AND error IS NULL "
            "AND approval_id IS NOT NULL "
            "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
            "OR (event_type = 'knowledge_search_started' "
            "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
            "AND tool_id IS NULL AND tool_name IS NULL "
            "AND success IS NULL AND error_type IS NULL AND error IS NULL "
            "AND approval_id IS NULL "
            "AND knowledge_search_id IS NOT NULL AND hit_count IS NULL) "
            "OR (event_type = 'knowledge_search_completed' "
            "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
            "AND tool_id IS NULL AND tool_name IS NULL "
            "AND success IS NULL AND error_type IS NULL AND error IS NULL "
            "AND approval_id IS NULL "
            "AND knowledge_search_id IS NOT NULL AND hit_count IS NOT NULL "
            "AND hit_count >= 0) "
            "OR (event_type = 'knowledge_search_failed' "
            "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
            "AND tool_id IS NULL AND tool_name IS NULL "
            "AND success IS NULL AND error_type IS NULL AND error IS NOT NULL "
            "AND approval_id IS NULL "
            "AND knowledge_search_id IS NOT NULL AND hit_count IS NULL)",
            name="ck_run_events_event_structure",
        ),
        {"comment": "Run 事件表，按序号保存状态变更历史"},
    )
