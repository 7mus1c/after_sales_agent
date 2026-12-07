"""Add worker crash recovery.

Revision ID: a1c4f7d9e2b3
Revises: f6a1c8d4e2b7

升级内容：
1. agent_runs 新增 execution_token：Worker 领取或超时接管时递增，
   旧 Worker 的 Run 写回与工具业务写入必须匹配当前令牌。
2. agent_runs / run_events 状态 CHECK 增加 recovering：
   超时 Run 不再直接失败，而是交给持久化恢复任务从 Checkpoint 继续。
3. recovery_tasks.approval_id 允许为空，新增 kind：
   - approval：人工审批决策恢复（保持原有行为）；
   - crash：普通 Worker 崩溃/超时后的 Checkpoint 恢复。
4. 偏唯一索引保证同一个 Run 的同一次 attempt 最多只有一条 crash 任务。

Downgrade 数据损失说明：
- recovering 状态在旧结构中无法表达，回退时把对应 Run 统一标记为 failed，
  并删除 status='recovering' 的历史状态事件；
- crash 恢复任务是本次新增能力，回退时删除。

Checkpoint 内部表继续由 LangGraph AsyncPostgresSaver.setup() 管理，
本迁移不创建、不修改第三方 Checkpoint 表。
"""

import sqlalchemy as sa
from alembic import op

revision: str = "a1c4f7d9e2b3"
down_revision: str | None = "f6a1c8d4e2b7"
branch_labels = None
depends_on = None


RUN_STATUS_VALUES = (
    "'queued', 'running', 'recovering', 'waiting_approval', "
    "'completed', 'failed', 'cancelled'"
)
OLD_RUN_STATUS_VALUES = (
    "'queued', 'running', 'waiting_approval', 'completed', 'failed', 'cancelled'"
)

RECOVERY_KIND_CHECK = "kind IN ('approval', 'crash')"
RECOVERY_KIND_REFERENCE_CHECK = (
    "(kind = 'approval' AND approval_id IS NOT NULL) "
    "OR (kind = 'crash' AND approval_id IS NULL)"
)


def upgrade() -> None:
    """加入执行权令牌、recovering 状态与普通执行恢复任务。"""

    # 1. Run 执行权令牌。已有数据沿用默认值 0，下一次领取/接管时递增。
    op.add_column(
        "agent_runs",
        sa.Column(
            "execution_token",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
            comment=(
                "本次执行权令牌：Worker 领取或超时接管时递增；"
                "旧 Worker 的 Run 写回与工具业务写入必须匹配当前令牌"
            ),
        ),
    )

    # 2. Run 与事件状态扩展 recovering。
    op.drop_constraint("ck_agent_runs_status", "agent_runs", type_="check")
    op.create_check_constraint(
        "ck_agent_runs_status",
        "agent_runs",
        f"status IN ({RUN_STATUS_VALUES})",
    )
    op.drop_constraint("ck_run_events_status", "run_events", type_="check")
    op.create_check_constraint(
        "ck_run_events_status",
        "run_events",
        f"status IN ({RUN_STATUS_VALUES})",
    )

    # 3. 恢复任务扩展为统一模型。
    op.alter_column(
        "recovery_tasks",
        "approval_id",
        existing_type=sa.Uuid(),
        nullable=True,
    )
    op.add_column(
        "recovery_tasks",
        sa.Column(
            "kind",
            sa.String(length=20),
            server_default=sa.text("'approval'"),
            nullable=False,
            comment="恢复任务来源：approval（审批决策）或 crash（Worker 崩溃接管）",
        ),
    )
    op.create_check_constraint(
        "ck_recovery_tasks_kind", "recovery_tasks", RECOVERY_KIND_CHECK
    )
    op.create_check_constraint(
        "ck_recovery_tasks_kind_reference",
        "recovery_tasks",
        RECOVERY_KIND_REFERENCE_CHECK,
    )

    # 4. 同一个 Run、同一次 attempt 只允许一条普通执行恢复任务。
    op.create_index(
        "uq_recovery_tasks_run_attempt_crash",
        "recovery_tasks",
        ["run_id", "attempt"],
        unique=True,
        postgresql_where=sa.text("kind = 'crash'"),
    )


def downgrade() -> None:
    """回退崩溃恢复能力；旧结构无法表达的恢复状态统一收敛为 failed。"""

    op.drop_index(
        "uq_recovery_tasks_run_attempt_crash", table_name="recovery_tasks"
    )
    op.drop_constraint(
        "ck_recovery_tasks_kind_reference", "recovery_tasks", type_="check"
    )
    op.drop_constraint("ck_recovery_tasks_kind", "recovery_tasks", type_="check")
    op.execute("DELETE FROM recovery_tasks WHERE kind = 'crash'")
    op.drop_column("recovery_tasks", "kind")
    op.alter_column(
        "recovery_tasks",
        "approval_id",
        existing_type=sa.Uuid(),
        nullable=False,
    )

    # recovering 在旧 CHECK 中不合法：先收敛 Run 与历史事件。
    op.execute(
        "UPDATE agent_runs SET status = 'failed', "
        "error = COALESCE(error, 'Agent Run 恢复状态已回退为失败。') "
        "WHERE status = 'recovering'"
    )
    op.execute("DELETE FROM run_events WHERE status = 'recovering'")

    op.drop_constraint("ck_run_events_status", "run_events", type_="check")
    op.create_check_constraint(
        "ck_run_events_status",
        "run_events",
        f"status IN ({OLD_RUN_STATUS_VALUES})",
    )
    op.drop_constraint("ck_agent_runs_status", "agent_runs", type_="check")
    op.create_check_constraint(
        "ck_agent_runs_status",
        "agent_runs",
        f"status IN ({OLD_RUN_STATUS_VALUES})",
    )

    op.drop_column("agent_runs", "execution_token")
