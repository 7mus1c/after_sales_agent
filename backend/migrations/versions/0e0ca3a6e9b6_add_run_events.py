"""Add run events.

Revision ID: 0e0ca3a6e9b6
Revises: d3f5eac7b921
Create Date: 2026-12-04 19:58:08.771899

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0e0ca3a6e9b6"
down_revision: str | Sequence[str] | None = "d3f5eac7b921"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """创建 Run 事件表，按 Run 和序号保存状态变更历史。"""

    op.create_table(
        "run_events",
        sa.Column("run_id", sa.Uuid(), nullable=False, comment="事件所属的 Run ID"),
        sa.Column(
            "seq", sa.Integer(), nullable=False, comment="Run 内的序号，从 1 开始递增"
        ),
        sa.Column(
            "event_type",
            sa.String(length=40),
            nullable=False,
            comment="事件类型，当前只有 status_changed",
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            comment="变更后的 Run 状态",
        ),
        sa.Column(
            "attempt",
            sa.Integer(),
            nullable=False,
            comment="事件所属的执行尝试编号",
        ),
        sa.Column(
            "error", sa.Text(), nullable=True, comment="失败原因，只有 failed 事件有值"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
            comment="事件写入时间",
        ),
        sa.CheckConstraint(
            "event_type IN ('status_changed')", name="ck_run_events_event_type"
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_run_events_status",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], ["agent_runs.id"], name="fk_run_events_run", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("run_id", "seq"),
        comment="Run 事件表，按序号保存状态变更历史",
    )


def downgrade() -> None:
    """删除 Run 事件表。"""

    op.drop_table("run_events")
