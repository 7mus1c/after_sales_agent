from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.agent_run import AgentRunStatus


class RunEventType(StrEnum):
    """事件的种类。当前只有状态变更，之后随功能上线逐步加入步骤、工具和审批事件。"""

    STATUS_CHANGED = "status_changed"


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
        String(40), comment="事件类型，当前只有 status_changed"
    )
    status: Mapped[str] = mapped_column(String(20), comment="变更后的 Run 状态")
    attempt: Mapped[int] = mapped_column(comment="事件所属的执行尝试编号")
    error: Mapped[str | None] = mapped_column(
        Text, comment="失败原因，只有 failed 事件有值"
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
        # 事件类型和状态必须在枚举里。
        CheckConstraint(
            f"event_type IN ({_sql_in(RunEventType)})", name="ck_run_events_event_type"
        ),
        # 状态必须在 AgentRunStatus 枚举里。
        CheckConstraint(
            f"status IN ({_sql_in(AgentRunStatus)})", name="ck_run_events_status"
        ),
        {"comment": "Run 事件表，按序号保存状态变更历史"},
    )
