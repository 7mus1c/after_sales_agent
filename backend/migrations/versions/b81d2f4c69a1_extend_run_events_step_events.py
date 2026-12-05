"""Extend run events with step lifecycle events.

Revision ID: b81d2f4c69a1
Revises: 0e0ca3a6e9b6
Create Date: 2026-12-06 01:30:00.000000

升级内容：
1. 扩展 event_type CHECK，允许 step_started / step_completed / step_failed。
2. status 改为可空（仅 status_changed 事件携带）。
3. 新增 step_id UUID、step_name VARCHAR(100)，均可空。
4. 新增事件结构 CHECK：status_changed 必带 status 且无 step 字段；
   step_* 必带 step_id/step_name 且 status 为 NULL。

Downgrade 数据损失说明：Step 事件（step_started/step_completed/step_failed）
在旧结构（status NOT NULL、无 step 字段）下无法表达，回退前必须显式删除。
本迁移的 downgrade 会先 DELETE 这些事件并在下方注释中明确记录该损失，
不存在静默的无损回退。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text

# revision identifiers, used by Alembic.
revision: str = "b81d2f4c69a1"
down_revision: str | Sequence[str] | None = "0e0ca3a6e9b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STRUCTURE_CHECK = (
    "(event_type = 'status_changed' AND status IS NOT NULL "
    "AND step_id IS NULL AND step_name IS NULL) "
    "OR (event_type IN ('step_started', 'step_completed', 'step_failed') "
    "AND status IS NULL AND step_id IS NOT NULL AND step_name IS NOT NULL)"
)


def upgrade() -> None:
    """扩展 run_events 以支持 Step 事件。"""

    # 1. event_type 合法值扩展
    op.drop_constraint("ck_run_events_event_type", "run_events", type_="check")
    op.create_check_constraint(
        "ck_run_events_event_type",
        "run_events",
        "event_type IN ('status_changed', 'step_started', 'step_completed', 'step_failed')",
    )

    # 2. status 改为可空
    op.alter_column(
        "run_events",
        "status",
        existing_type=sa.String(length=20),
        nullable=True,
        comment="变更后的 Run 状态；仅 status_changed 事件有值",
    )

    # 3. 新增 step 字段
    op.add_column(
        "run_events",
        sa.Column(
            "step_id",
            sa.Uuid(),
            nullable=True,
            comment="LangGraph 节点执行事件的 run_id；仅 Step 事件有值",
        ),
    )
    op.add_column(
        "run_events",
        sa.Column(
            "step_name",
            sa.String(length=100),
            nullable=True,
            comment="节点名称；仅 Step 事件有值",
        ),
    )

    # 4. 事件结构 CHECK
    op.create_check_constraint(
        "ck_run_events_event_structure",
        "run_events",
        STRUCTURE_CHECK,
    )


def downgrade() -> None:
    """回退 Step 事件能力。

    数据损失说明：已写入的 step_started/step_completed/step_failed 事件
    在旧结构（status NOT NULL、无 step_id/step_name 列）下无法表达，
    必须先删除。这里显式删除并记录该损失，不做静默处理。
    """

    op.execute(
        text(
            "DELETE FROM run_events "
            "WHERE event_type IN ('step_started', 'step_completed', 'step_failed')"
        )
    )

    op.drop_constraint("ck_run_events_event_structure", "run_events", type_="check")
    op.drop_column("run_events", "step_name")
    op.drop_column("run_events", "step_id")

    op.alter_column(
        "run_events",
        "status",
        existing_type=sa.String(length=20),
        nullable=False,
        comment="变更后的 Run 状态",
    )

    op.drop_constraint("ck_run_events_event_type", "run_events", type_="check")
    op.create_check_constraint(
        "ck_run_events_event_type",
        "run_events",
        "event_type IN ('status_changed')",
    )
