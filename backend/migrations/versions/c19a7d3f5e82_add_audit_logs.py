"""Add unified business audit log.

Revision ID: c19a7d3f5e82
Revises: b7d2e4f8a1c3

升级内容：
1. 新增 audit_logs：跨业务域的统一审计记录（只追加）。
   - 现有 ComplaintAction 只是投诉领域审计，退款 / 审批 / 工单没有
     统一的查询入口；
   - 记录租户、操作者、动作、对象、结果、关联 Run 与安全摘要；
   - 不保存密码、Token、支付凭据与完整个人信息。
2. 建立租户 + 时间、动作、操作者、业务对象、Run 五组索引。
3. 插入 audit:read 权限目录；角色绑定由各租户自行分配
   （与 agent:approve、agent:trace 的约定一致）。

Downgrade 说明：删除权限与角色绑定后直接删表。审计表属于本次新增能力，
旧结构无法表达，回退时一并丢弃。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

revision: str = "c19a7d3f5e82"
down_revision: str | None = "b7d2e4f8a1c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "audit_logs",
        sa.Column(
            "id",
            sa.Uuid(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
            comment="审计记录唯一 ID",
        ),
        sa.Column(
            "tenant_id",
            sa.Uuid(as_uuid=True),
            nullable=False,
            comment="所属租户 ID",
        ),
        sa.Column(
            "actor_id",
            sa.Uuid(as_uuid=True),
            nullable=True,
            comment="操作者用户 ID；系统触发时为空",
        ),
        sa.Column(
            "action",
            sa.String(length=100),
            nullable=False,
            comment="操作类型，例如 refund.created、approval.approved",
        ),
        sa.Column(
            "resource_type",
            sa.String(length=50),
            nullable=False,
            comment="业务对象类型，例如 refund、approval、ticket",
        ),
        sa.Column(
            "resource_id",
            sa.Uuid(as_uuid=True),
            nullable=True,
            comment="业务对象 ID；批量或系统动作可为空",
        ),
        sa.Column(
            "run_id",
            sa.Uuid(as_uuid=True),
            nullable=True,
            comment="关联 Agent Run ID；与 Run 无关时为空",
        ),
        sa.Column(
            "result",
            sa.String(length=20),
            server_default=sa.text("'success'"),
            nullable=False,
            comment="操作结果：success、failure、denied",
        ),
        sa.Column(
            "before_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment="变更前安全摘要",
        ),
        sa.Column(
            "after_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment="变更后安全摘要",
        ),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment="安全的附加信息，禁止存放敏感数据",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
            comment="审计创建时间",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_audit_logs_tenant"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "actor_id"],
            ["users.tenant_id", "users.id"],
            name="fk_audit_logs_actor_tenant",
        ),
        # Run 被清理时保留审计行，只把关联置空。
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["agent_runs.id"],
            name="fk_audit_logs_run",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "result IN ('success', 'failure', 'denied')",
            name="ck_audit_logs_result",
        ),
        sa.PrimaryKeyConstraint("id"),
        comment="统一业务审计日志，只追加不修改",
    )
    op.create_index(
        "ix_audit_logs_tenant_created",
        "audit_logs",
        ["tenant_id", "created_at", "id"],
    )
    op.create_index(
        "ix_audit_logs_tenant_action",
        "audit_logs",
        ["tenant_id", "action", "created_at"],
    )
    op.create_index(
        "ix_audit_logs_tenant_actor",
        "audit_logs",
        ["tenant_id", "actor_id", "created_at"],
    )
    op.create_index(
        "ix_audit_logs_resource",
        "audit_logs",
        ["tenant_id", "resource_type", "resource_id", "created_at"],
    )
    op.create_index(
        "ix_audit_logs_run", "audit_logs", ["run_id", "created_at"]
    )

    op.execute(
        text(
            "INSERT INTO permissions (name, code, description) "
            "VALUES ('审计日志查询', 'audit:read', "
            "'查询退款、审批、工单与工具执行的统一业务审计') "
            "ON CONFLICT (code) DO NOTHING"
        )
    )


def downgrade() -> None:
    op.execute(
        text(
            "DELETE FROM role_permissions WHERE permission_id IN "
            "(SELECT id FROM permissions WHERE code = 'audit:read')"
        )
    )
    op.execute(text("DELETE FROM permissions WHERE code = 'audit:read'"))
    op.drop_index("ix_audit_logs_run", table_name="audit_logs")
    op.drop_index("ix_audit_logs_resource", table_name="audit_logs")
    op.drop_index("ix_audit_logs_tenant_actor", table_name="audit_logs")
    op.drop_index("ix_audit_logs_tenant_action", table_name="audit_logs")
    op.drop_index("ix_audit_logs_tenant_created", table_name="audit_logs")
    op.drop_table("audit_logs")
