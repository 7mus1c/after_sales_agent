"""Add approval, recovery task, tool execution and checkpoint thread support.

Revision ID: c7a1e5b9d2f4
Revises: 4d7c9e2a1b58
Create Date: 2026-12-06 20:00:00.000000

升级内容：
1. agent_runs 新增 thread_id（稳定 Checkpoint 线程），并扩展状态
   CHECK，允许 waiting_approval。
2. 新增 approvals：高风险工具审批单，保存参数快照。
3. 新增 recovery_tasks：审批决策后的恢复任务，支持租约与 fencing token。
4. 新增 tool_executions：有副作用工具的事务内幂等记录。
5. run_events 新增 approval_id 与 approval_* 事件类型，并重建结构 CHECK。
6. 插入 agent:approve 权限目录。

Downgrade 数据损失说明：approval_* 事件在旧结构（无 approval_id 列，事件
类型 CHECK 不含审批事件）下无法表达，回退前显式删除；审批、恢复任务与
工具执行记录随表一起删除。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

revision: str = "c7a1e5b9d2f4"
down_revision: str | Sequence[str] | None = "4d7c9e2a1b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


RUN_STATUS_VALUES = (
    "'queued', 'running', 'waiting_approval', 'completed', 'failed', 'cancelled'"
)

EVENT_TYPE_VALUES = (
    "'status_changed', 'step_started', 'step_completed', 'step_failed', "
    "'tool_started', 'tool_completed', 'tool_failed', "
    "'approval_requested', 'approval_resolved', 'approval_expired', "
    "'approval_cancelled'"
)

OLD_EVENT_STRUCTURE_CHECK = (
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

NEW_EVENT_STRUCTURE_CHECK = (
    "(event_type = 'status_changed' AND status IS NOT NULL "
    "AND step_id IS NULL AND step_name IS NULL "
    "AND tool_id IS NULL AND tool_name IS NULL "
    "AND success IS NULL AND error_type IS NULL "
    "AND approval_id IS NULL) "
    "OR (event_type IN ('step_started', 'step_completed', 'step_failed') "
    "AND status IS NULL AND step_id IS NOT NULL AND step_name IS NOT NULL "
    "AND tool_id IS NULL AND tool_name IS NULL "
    "AND success IS NULL AND error_type IS NULL "
    "AND approval_id IS NULL) "
    "OR (event_type = 'tool_started' "
    "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
    "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
    "AND success IS NULL AND error_type IS NULL AND error IS NULL "
    "AND approval_id IS NULL) "
    "OR (event_type = 'tool_completed' "
    "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
    "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
    "AND error_type IS NULL AND error IS NULL "
    "AND approval_id IS NULL) "
    "OR (event_type = 'tool_failed' "
    "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
    "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
    "AND success IS NULL AND approval_id IS NULL) "
    "OR (event_type IN ('approval_requested', 'approval_resolved', "
    "'approval_expired', 'approval_cancelled') "
    "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
    "AND tool_id IS NULL AND tool_name IS NULL "
    "AND success IS NULL AND error_type IS NULL AND error IS NULL "
    "AND approval_id IS NOT NULL)"
)


def upgrade() -> None:
    """新增审批、恢复任务、工具执行与 Checkpoint 线程支持。"""

    # 1. Run 的稳定 Checkpoint 线程 ID。
    op.add_column(
        "agent_runs",
        sa.Column(
            "thread_id",
            sa.String(length=100),
            nullable=True,
            comment=(
                "LangGraph Checkpoint 使用的稳定线程 ID，由服务端生成；"
                "实际执行线程在 Run ID 基础上拼接 attempt"
            ),
        ),
    )
    op.execute("UPDATE agent_runs SET thread_id = 'run-' || id")
    op.alter_column(
        "agent_runs",
        "thread_id",
        nullable=False,
        server_default=sa.text("('run-' || gen_random_uuid())"),
    )
    op.create_unique_constraint(
        "uq_agent_runs_thread_id", "agent_runs", ["thread_id"]
    )

    # 2. Run 状态扩展 waiting_approval。
    op.drop_constraint("ck_agent_runs_status", "agent_runs", type_="check")
    op.create_check_constraint(
        "ck_agent_runs_status",
        "agent_runs",
        f"status IN ({RUN_STATUS_VALUES})",
    )
    op.alter_column(
        "agent_runs",
        "status",
        existing_type=sa.String(length=20),
        type_=sa.String(length=30),
    )

    # 3. 审批单。
    op.create_table(
        "approvals",
        sa.Column(
            "id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("tool_call_id", sa.String(length=128), nullable=False),
        sa.Column("tool_name", sa.String(length=100), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "approval_type",
            sa.String(length=50),
            server_default=sa.text("'tool_call'"),
            nullable=False,
        ),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("payload_snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("requested_by", sa.Uuid(), nullable=False),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.Column("decision", sa.String(length=20), nullable=True),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["run_id"], ["agent_runs.id"], name="fk_approvals_run", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_approvals_tenant"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "requested_by"],
            ["users.tenant_id", "users.id"],
            name="fk_approvals_requested_by_tenant",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "decided_by"],
            ["users.tenant_id", "users.id"],
            name="fk_approvals_decided_by_tenant",
        ),
        sa.UniqueConstraint(
            "run_id",
            "attempt",
            "tool_call_id",
            name="uq_approvals_run_attempt_tool_call",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'expired', 'cancelled')",
            name="ck_approvals_status",
        ),
        sa.CheckConstraint(
            "decision IS NULL OR decision IN "
            "('approved', 'rejected', 'expired', 'cancelled')",
            name="ck_approvals_decision",
        ),
        sa.CheckConstraint(
            "(status = 'pending' AND decision IS NULL AND decided_by IS NULL "
            "AND decided_at IS NULL AND rejection_reason IS NULL) "
            "OR (status = 'approved' AND decision = 'approved' "
            "AND decided_by IS NOT NULL AND decided_at IS NOT NULL) "
            "OR (status = 'rejected' AND decision = 'rejected' "
            "AND decided_by IS NOT NULL AND decided_at IS NOT NULL) "
            "OR (status = 'expired' AND decision = 'expired' "
            "AND decided_at IS NOT NULL) "
            "OR (status = 'cancelled' AND decision = 'cancelled' "
            "AND decided_at IS NOT NULL)",
            name="ck_approvals_state_consistency",
        ),
        comment="高风险工具执行前的人工审批单",
    )
    op.create_index(
        "ix_approvals_run", "approvals", ["run_id", "attempt", "created_at"]
    )
    op.create_index(
        "ix_approvals_tenant_status",
        "approvals",
        ["tenant_id", "status", "created_at"],
    )
    op.create_index(
        "ix_approvals_pending_expiry",
        "approvals",
        ["expires_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )

    # 4. 恢复任务。
    op.create_table(
        "recovery_tasks",
        sa.Column(
            "id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("approval_id", sa.Uuid(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("lease_owner", sa.String(length=100), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "fencing_token",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["agent_runs.id"],
            name="fk_recovery_tasks_run",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["approval_id"],
            ["approvals.id"],
            name="fk_recovery_tasks_approval",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_recovery_tasks_tenant"
        ),
        sa.UniqueConstraint("approval_id", name="uq_recovery_tasks_approval"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_recovery_tasks_status",
        ),
        sa.CheckConstraint(
            "(status = 'running' AND lease_owner IS NOT NULL "
            "AND lease_expires_at IS NOT NULL) "
            "OR (status <> 'running' AND lease_owner IS NULL "
            "AND lease_expires_at IS NULL)",
            name="ck_recovery_tasks_lease",
        ),
        sa.CheckConstraint(
            "fencing_token >= 0", name="ck_recovery_tasks_fencing_token"
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_recovery_tasks_attempts"),
        comment="审批决策后的 Graph 恢复任务，支持租约与 fencing token",
    )
    op.create_index(
        "ix_recovery_tasks_claim",
        "recovery_tasks",
        ["available_at", "id"],
        postgresql_where=sa.text(
            "status = 'pending' OR "
            "(status = 'running' AND lease_expires_at IS NOT NULL)"
        ),
    )
    op.create_index(
        "ix_recovery_tasks_run", "recovery_tasks", ["run_id", "status"]
    )

    # 5. 工具执行幂等记录。
    op.create_table(
        "tool_executions",
        sa.Column(
            "id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("tool_call_id", sa.String(length=128), nullable=False),
        sa.Column("tool_name", sa.String(length=100), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'running'"),
            nullable=False,
        ),
        sa.Column(
            "input_snapshot", postgresql.JSONB(), nullable=False
        ),
        sa.Column(
            "output_snapshot", postgresql.JSONB(), nullable=True
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["agent_runs.id"],
            name="fk_tool_executions_run",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_tool_executions_tenant"
        ),
        sa.UniqueConstraint(
            "run_id",
            "attempt",
            "tool_call_id",
            name="uq_tool_executions_run_attempt_tool_call",
        ),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed')",
            name="ck_tool_executions_status",
        ),
        sa.CheckConstraint(
            "(status = 'succeeded' AND output_snapshot IS NOT NULL "
            "AND finished_at IS NOT NULL) "
            "OR (status IN ('running', 'failed'))",
            name="ck_tool_executions_state_consistency",
        ),
        comment="有副作用工具的执行记录，用于事务内幂等与结果回放",
    )
    op.create_index(
        "ix_tool_executions_run", "tool_executions", ["run_id", "attempt"]
    )

    # 6. Run 事件：审批字段与审批事件。
    op.add_column(
        "run_events",
        sa.Column(
            "approval_id",
            sa.Uuid(),
            nullable=True,
            comment="关联的审批单 ID；仅 approval_* 事件有值",
        ),
    )
    op.create_foreign_key(
        "fk_run_events_approval",
        "run_events",
        "approvals",
        ["approval_id"],
        ["id"],
        ondelete="CASCADE",
    )

    op.drop_constraint("ck_run_events_event_type", "run_events", type_="check")
    op.create_check_constraint(
        "ck_run_events_event_type",
        "run_events",
        f"event_type IN ({EVENT_TYPE_VALUES})",
    )
    op.drop_constraint("ck_run_events_status", "run_events", type_="check")
    op.create_check_constraint(
        "ck_run_events_status",
        "run_events",
        f"status IN ({RUN_STATUS_VALUES})",
    )
    op.drop_constraint(
        "ck_run_events_event_structure", "run_events", type_="check"
    )
    op.create_check_constraint(
        "ck_run_events_event_structure",
        "run_events",
        NEW_EVENT_STRUCTURE_CHECK,
    )

    # 7. 审批权限目录（角色绑定由各租户自行分配）。
    op.execute(
        text(
            "INSERT INTO permissions (name, code, description) "
            "VALUES ('Agent 审批', 'agent:approve', '审批高风险 Agent 工具调用') "
            "ON CONFLICT (code) DO NOTHING"
        )
    )


def downgrade() -> None:
    """回退第十一章能力。"""

    # approval_* 事件在旧结构中无法表达，先显式删除。
    op.execute(text("DELETE FROM run_events WHERE event_type LIKE 'approval_%'"))

    op.drop_constraint(
        "ck_run_events_event_structure", "run_events", type_="check"
    )
    op.create_check_constraint(
        "ck_run_events_event_structure",
        "run_events",
        OLD_EVENT_STRUCTURE_CHECK,
    )
    op.drop_constraint("ck_run_events_status", "run_events", type_="check")
    op.create_check_constraint(
        "ck_run_events_status",
        "run_events",
        "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
    )
    op.drop_constraint("ck_run_events_event_type", "run_events", type_="check")
    op.create_check_constraint(
        "ck_run_events_event_type",
        "run_events",
        "event_type IN ('status_changed', 'step_started', 'step_completed', "
        "'step_failed', 'tool_started', 'tool_completed', 'tool_failed')",
    )
    op.drop_constraint("fk_run_events_approval", "run_events", type_="foreignkey")
    op.drop_column("run_events", "approval_id")

    op.drop_index("ix_tool_executions_run", table_name="tool_executions")
    op.drop_table("tool_executions")

    op.drop_index("ix_recovery_tasks_run", table_name="recovery_tasks")
    op.drop_index("ix_recovery_tasks_claim", table_name="recovery_tasks")
    op.drop_table("recovery_tasks")

    op.drop_index("ix_approvals_pending_expiry", table_name="approvals")
    op.drop_index("ix_approvals_tenant_status", table_name="approvals")
    op.drop_index("ix_approvals_run", table_name="approvals")
    op.drop_table("approvals")

    op.drop_constraint("ck_agent_runs_status", "agent_runs", type_="check")
    op.create_check_constraint(
        "ck_agent_runs_status",
        "agent_runs",
        "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
    )
    op.alter_column(
        "agent_runs",
        "status",
        existing_type=sa.String(length=30),
        type_=sa.String(length=20),
    )

    op.drop_constraint(
        "uq_agent_runs_thread_id", "agent_runs", type_="unique"
    )
    op.drop_column("agent_runs", "thread_id")

    op.execute(text("DELETE FROM permissions WHERE code = 'agent:approve'"))
