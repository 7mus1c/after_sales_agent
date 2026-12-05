"""Extend run events with tool lifecycle events.

Revision ID: 4d7c9e2a1b58
Revises: b81d2f4c69a1
Create Date: 2026-12-06 05:00:00.000000

升级内容：
1. 扩展 event_type CHECK，允许 tool_started / tool_completed / tool_failed。
2. 新增 tool_id UUID、tool_name VARCHAR(100)、success BOOLEAN、error_type
   VARCHAR(100)，全部可空，旧记录保持 NULL。
3. 重建事件结构 CHECK，把 Tool 事件纳入结构约束：
   - status_changed 不得携带 step/tool 字段；
   - step_* 不得携带 tool 字段；
   - tool_started 不得携带 success/error/error_type；
   - tool_completed 的 success 可为 true/false/NULL，不得携带 error/error_type；
   - tool_failed 不得携带 success，可携带 error_type 与 error。

Downgrade 数据损失说明：Tool 事件（tool_started/tool_completed/tool_failed）
在旧结构（无 tool 列、结构 CHECK 不含 Tool 分支）下无法表达，回退前必须显式
删除。本迁移的 downgrade 会先 DELETE 这些事件并在下方注释中明确记录该损失，
不存在静默的无损回退。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text

# revision identifiers, used by Alembic.
revision: str = "4d7c9e2a1b58"
down_revision: str | Sequence[str] | None = "b81d2f4c69a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STEP_STRUCTURE_CHECK = (
    "(event_type = 'status_changed' AND status IS NOT NULL "
    "AND step_id IS NULL AND step_name IS NULL) "
    "OR (event_type IN ('step_started', 'step_completed', 'step_failed') "
    "AND status IS NULL AND step_id IS NOT NULL AND step_name IS NOT NULL)"
)

TOOL_STRUCTURE_CHECK = (
    "(event_type = 'status_changed' AND status IS NOT NULL "
    "AND step_id IS NULL AND step_name IS NULL "
    "AND tool_id IS NULL AND tool_name IS NULL "
    "AND success IS NULL AND error_type IS NULL) "
    "OR (event_type IN ('step_started', 'step_completed', 'step_failed') "
    "AND status IS NULL AND step_id IS NOT NULL AND step_name IS NOT NULL "
    "AND tool_id IS NULL AND tool_name IS NULL "
    "AND success IS NULL AND error_type IS NULL) "
    "OR (event_type = 'tool_started' "
    "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
    "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
    "AND success IS NULL AND error_type IS NULL AND error IS NULL) "
    "OR (event_type = 'tool_completed' "
    "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
    "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
    "AND error_type IS NULL AND error IS NULL) "
    "OR (event_type = 'tool_failed' "
    "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
    "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
    "AND success IS NULL)"
)


def upgrade() -> None:
    """扩展 run_events 以支持 Tool 事件。"""

    # 1. 事件结构 CHECK 引用新增列，先删除旧约束。
    op.drop_constraint("ck_run_events_event_structure", "run_events", type_="check")

    # 2. 新增 Tool 专属字段，全部可空，历史记录保持 NULL。
    op.add_column(
        "run_events",
        sa.Column(
            "tool_id",
            sa.Uuid(),
            nullable=True,
            comment="LangChain Tool Runnable 的 run_id；仅 Tool 事件有值",
        ),
    )
    op.add_column(
        "run_events",
        sa.Column(
            "tool_name",
            sa.String(length=100),
            nullable=True,
            comment="工具名称；仅 Tool 事件有值",
        ),
    )
    op.add_column(
        "run_events",
        sa.Column(
            "success",
            sa.Boolean(),
            nullable=True,
            comment="工具的业务执行结果；仅 tool_completed 事件可能为 true/false，其余为 NULL",
        ),
    )
    op.add_column(
        "run_events",
        sa.Column(
            "error_type",
            sa.String(length=100),
            nullable=True,
            comment="工具异常类型；仅 tool_failed 事件有值",
        ),
    )

    # 3. event_type 合法值扩展
    op.drop_constraint("ck_run_events_event_type", "run_events", type_="check")
    op.create_check_constraint(
        "ck_run_events_event_type",
        "run_events",
        "event_type IN ('status_changed', 'step_started', 'step_completed', "
        "'step_failed', 'tool_started', 'tool_completed', 'tool_failed')",
    )

    # 4. 重建事件结构 CHECK，纳入 Tool 事件
    op.create_check_constraint(
        "ck_run_events_event_structure",
        "run_events",
        TOOL_STRUCTURE_CHECK,
    )


def downgrade() -> None:
    """回退 Tool 事件能力。

    数据损失说明：已写入的 tool_started/tool_completed/tool_failed 事件
    在旧结构（无 tool_id/tool_name/success/error_type 列，结构 CHECK 不含
    Tool 分支）下无法表达，必须先删除。这里显式删除并记录该损失，
    不做静默处理；status_changed 与 step_* 事件完整保留。
    """

    op.execute(
        text(
            "DELETE FROM run_events "
            "WHERE event_type IN ('tool_started', 'tool_completed', 'tool_failed')"
        )
    )

    op.drop_constraint("ck_run_events_event_structure", "run_events", type_="check")
    op.drop_column("run_events", "error_type")
    op.drop_column("run_events", "success")
    op.drop_column("run_events", "tool_name")
    op.drop_column("run_events", "tool_id")

    op.drop_constraint("ck_run_events_event_type", "run_events", type_="check")
    op.create_check_constraint(
        "ck_run_events_event_type",
        "run_events",
        "event_type IN ('status_changed', 'step_started', 'step_completed', 'step_failed')",
    )

    op.create_check_constraint(
        "ck_run_events_event_structure",
        "run_events",
        STEP_STRUCTURE_CHECK,
    )
