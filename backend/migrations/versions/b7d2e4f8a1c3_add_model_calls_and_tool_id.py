"""Add model call statistics and tool execution correlation.

Revision ID: b7d2e4f8a1c3
Revises: a1c4f7d9e2b3

升级内容：
1. 新增 model_calls：模型调用级的 token 与耗时统计。
   - 现有 agent_runs / run_events 只有 Run 级信息，无法表达一次 Attempt
     内的多次模型调用，也无法保存 Provider 返回的真实 usage；
   - 唯一约束 (run_id, attempt, call_id) 保证同一个 LangChain 模型运行事件
     重复投递时只写入一次；
   - token 三列同时为空表示 unavailable，不使用字符数估算。
2. tool_executions 新增 tool_id：保存 Tool Runnable run_id，
   用于把持久化的执行快照与时间线 Tool 事件精确关联。
   该列为空时详情接口明确标注快照不可用，不伪造输入输出。
3. 插入 agent:trace 与 agent:trace:checkpoint 权限目录；
   角色绑定由各租户自行分配（与 agent:approve 的约定一致）。

Downgrade 说明：直接删除新增列与表；模型调用统计属于本次新增观测能力，
旧结构无法表达，回退时一并丢弃。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text

revision: str = "b7d2e4f8a1c3"
down_revision: str | None = "a1c4f7d9e2b3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_calls",
        sa.Column(
            "id",
            sa.Uuid(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
            comment="模型调用记录唯一 ID",
        ),
        sa.Column(
            "tenant_id",
            sa.Uuid(as_uuid=True),
            nullable=False,
            comment="所属租户 ID",
        ),
        sa.Column(
            "run_id",
            sa.Uuid(as_uuid=True),
            nullable=False,
            comment="所属 Run ID",
        ),
        sa.Column(
            "attempt", sa.Integer(), nullable=False, comment="所属执行尝试编号"
        ),
        sa.Column(
            "call_id",
            sa.String(length=128),
            nullable=False,
            comment="LangChain 模型运行 ID，用于同一调用事件的幂等去重",
        ),
        sa.Column(
            "model_name",
            sa.String(length=100),
            nullable=True,
            comment="模型标识；Provider 未提供时为空",
        ),
        sa.Column(
            "node_name",
            sa.String(length=100),
            nullable=True,
            comment="发起模型调用的 LangGraph 节点名",
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'running'"),
            nullable=False,
            comment="调用状态：running、succeeded、failed",
        ),
        sa.Column(
            "input_tokens",
            sa.Integer(),
            nullable=True,
            comment="输入 Token；Provider 未返回时为 NULL",
        ),
        sa.Column(
            "output_tokens",
            sa.Integer(),
            nullable=True,
            comment="输出 Token；Provider 未返回时为 NULL",
        ),
        sa.Column(
            "total_tokens",
            sa.Integer(),
            nullable=True,
            comment="总 Token；Provider 未返回时为 NULL",
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="调用开始时间；没有观察到开始事件时为空",
        ),
        sa.Column(
            "finished_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="调用结束时间",
        ),
        sa.Column(
            "error_type",
            sa.String(length=100),
            nullable=True,
            comment="模型异常类型；仅 failed 有值",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
            comment="记录创建时间",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["agent_runs.id"],
            name="fk_model_calls_run",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_model_calls_tenant"
        ),
        sa.UniqueConstraint(
            "run_id",
            "attempt",
            "call_id",
            name="uq_model_calls_run_attempt_call",
        ),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed')",
            name="ck_model_calls_status",
        ),
        sa.CheckConstraint(
            "(status = 'running' AND finished_at IS NULL) "
            "OR (status IN ('succeeded', 'failed') AND finished_at IS NOT NULL)",
            name="ck_model_calls_state_consistency",
        ),
        sa.CheckConstraint(
            "(input_tokens IS NULL AND output_tokens IS NULL "
            "AND total_tokens IS NULL) "
            "OR (input_tokens IS NOT NULL AND output_tokens IS NOT NULL "
            "AND total_tokens IS NOT NULL "
            "AND input_tokens >= 0 AND output_tokens >= 0 "
            "AND total_tokens >= 0)",
            name="ck_model_calls_token_consistency",
        ),
        comment="模型调用级 token 与耗时统计表",
    )
    op.create_index(
        "ix_model_calls_run_attempt",
        "model_calls",
        ["run_id", "attempt", "started_at", "id"],
    )
    op.create_index(
        "ix_model_calls_tenant", "model_calls", ["tenant_id", "created_at"]
    )

    op.add_column(
        "tool_executions",
        sa.Column(
            "tool_id",
            sa.Uuid(as_uuid=True),
            nullable=True,
            comment="LangChain Tool Runnable run_id，用于关联时间线 Tool 事件",
        ),
    )
    op.create_index(
        "ix_tool_executions_run_tool_id",
        "tool_executions",
        ["run_id", "attempt", "tool_id"],
    )

    # 轨迹详情与 Checkpoint 只读查看的权限目录（角色绑定由各租户自行分配）。
    op.execute(
        text(
            "INSERT INTO permissions (name, code, description) "
            "VALUES ('执行轨迹查看', 'agent:trace', "
            "'查看 Agent Run 的执行轨迹、工具快照与 Token 统计') "
            "ON CONFLICT (code) DO NOTHING"
        )
    )
    op.execute(
        text(
            "INSERT INTO permissions (name, code, description) "
            "VALUES ('Checkpoint 只读查看', 'agent:trace:checkpoint', "
            "'授权查看 LangGraph Checkpoint 的安全状态摘要') "
            "ON CONFLICT (code) DO NOTHING"
        )
    )


def downgrade() -> None:
    code_filter = "('agent:trace', 'agent:trace:checkpoint')"
    op.execute(
        text(
            "DELETE FROM role_permissions WHERE permission_id IN "
            f"(SELECT id FROM permissions WHERE code IN {code_filter})"
        )
    )
    op.execute(
        text(f"DELETE FROM permissions WHERE code IN {code_filter}")
    )
    op.drop_index(
        "ix_tool_executions_run_tool_id", table_name="tool_executions"
    )
    op.drop_column("tool_executions", "tool_id")
    op.drop_index("ix_model_calls_tenant", table_name="model_calls")
    op.drop_index("ix_model_calls_run_attempt", table_name="model_calls")
    op.drop_table("model_calls")
