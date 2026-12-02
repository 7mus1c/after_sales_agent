"""Extend the Agent Run lifecycle.

Revision ID: eb71d7e4a8c2
Revises: 6289d611c30e
"""

import sqlalchemy as sa
from alembic import op

revision = "eb71d7e4a8c2"
down_revision = "6289d611c30e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """加入取消与重试需要的字段、约束和索引，并兼容已有 Run。"""

    op.add_column("agent_runs", sa.Column("idempotency_key", sa.String(128)))
    op.add_column(
        "agent_runs",
        sa.Column("attempt", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("agent_runs", sa.Column("ticket_id", sa.Uuid()))
    op.add_column("agent_runs", sa.Column("deadline_at", sa.DateTime(timezone=True)))
    # 旧版已领取的任务按第一次尝试计数。仍在运行的旧记录交给超时扫描收尾。
    op.execute("UPDATE agent_runs SET attempt = 1 WHERE status <> 'queued'")
    op.execute("UPDATE agent_runs SET deadline_at = now() WHERE status = 'running'")
    op.drop_constraint("ck_agent_runs_status", "agent_runs", type_="check")
    op.create_check_constraint(
        "ck_agent_runs_status",
        "agent_runs",
        "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
    )
    op.create_unique_constraint(
        "uq_agent_runs_idempotency_key",
        "agent_runs",
        ["tenant_id", "user_id", "idempotency_key"],
    )
    op.create_index(
        "ix_agent_runs_owner",
        "agent_runs",
        ["tenant_id", "user_id", "created_at", "id"],
    )
    op.create_index(
        "ix_agent_runs_deadline",
        "agent_runs",
        ["deadline_at"],
        postgresql_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    """恢复第一版 Run 表，将旧约束不支持的取消状态转换为失败。"""

    op.execute(
        "UPDATE agent_runs SET status = 'failed', error = 'Agent Run 已取消。' WHERE status = 'cancelled'"
    )
    op.drop_index("ix_agent_runs_deadline", table_name="agent_runs")
    op.drop_index("ix_agent_runs_owner", table_name="agent_runs")
    op.drop_constraint("uq_agent_runs_idempotency_key", "agent_runs", type_="unique")
    op.drop_constraint("ck_agent_runs_status", "agent_runs", type_="check")
    op.create_check_constraint(
        "ck_agent_runs_status",
        "agent_runs",
        "status IN ('queued', 'running', 'completed', 'failed')",
    )
    op.drop_column("agent_runs", "deadline_at")
    op.drop_column("agent_runs", "ticket_id")
    op.drop_column("agent_runs", "attempt")
    op.drop_column("agent_runs", "idempotency_key")
