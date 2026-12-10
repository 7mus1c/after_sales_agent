"""baseline initial schema

Revision ID: 003bc1157e68
Revises:
Create Date: 2026-11-25 03:24:34.820615

历史说明：
- 该迁移最初是空操作。项目最早通过 ``Base.metadata.create_all()`` 建表，
  之后才引入 Alembic 并对已有数据库执行 ``alembic stamp head``。
- 8.22 起补齐 tenants / users / roles / permissions / role_permissions /
  user_roles 六张基础表，使**全新空库**可以完整 ``alembic upgrade head``。
- **已有数据库兼容性**：已存在的数据库 alembic_version 已位于 head，
  不会重新执行本迁移，因此本变更对既有数据库零影响（只影响全新库）。
  从未执行过迁移、也未用 create_all 建过表的存量库请先确认表结构，
  再执行 ``alembic stamp head`` 对齐版本（见 docs/8.22-deployment.md）。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "003bc1157e68"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """创建 RBAC 基础表（租户 / 用户 / 角色 / 权限及关联）。"""

    # 1. 租户表
    op.create_table(
        "tenants",
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
            comment="租户唯一 ID，UUID 主键",
        ),
        sa.Column("name", sa.String(length=100), nullable=False, comment="企业名称"),
        sa.Column(
            "code",
            sa.String(length=50),
            nullable=False,
            comment="企业唯一业务标识，不允许重复",
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("TRUE"),
            nullable=False,
            comment="租户是否启用，FALSE 表示租户被禁用",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
            comment="租户创建时间",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
            comment="租户最后更新时间",
        ),
        sa.PrimaryKeyConstraint("id"),
        comment="租户表，保存使用售后工单 Agent 平台的企业信息",
    )
    op.create_unique_constraint("uq_tenants_code", "tenants", ["code"])

    # 2. 用户表
    op.create_table(
        "users",
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
            comment="用户唯一 ID，UUID 主键",
        ),
        sa.Column(
            "tenant_id", sa.UUID(), nullable=False, comment="所属租户 ID，关联 tenants.id"
        ),
        sa.Column(
            "username",
            sa.String(length=50),
            nullable=False,
            comment="用户登录名称，同一租户内唯一",
        ),
        sa.Column(
            "email",
            sa.String(length=255),
            nullable=False,
            comment="用户邮箱，同一租户内唯一",
        ),
        sa.Column(
            "password",
            sa.String(length=255),
            nullable=False,
            comment="用户密码哈希值，只保存经过安全哈希处理的密码，禁止保存明文密码",
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("TRUE"),
            nullable=False,
            comment="用户是否启用，FALSE 表示禁止登录",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
            comment="用户创建时间",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("NOW()"),
            nullable=False,
            comment="用户最后更新时间",
        ),
        sa.UniqueConstraint("tenant_id", "username", name="uq_users_tenant_username"),
        sa.UniqueConstraint("tenant_id", "email", name="uq_users_tenant_email"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_users_tenant_id"),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_users_tenant"),
        comment="用户表，保存售后工单 Agent 平台的用户信息",
    )

    # 3. 角色表
    op.create_table(
        "roles",
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
            comment="角色唯一 ID，UUID 主键",
        ),
        sa.Column(
            "tenant_id", sa.UUID(), nullable=False, comment="所属租户 ID，关联 tenants.id"
        ),
        sa.Column(
            "name",
            sa.String(length=50),
            nullable=False,
            comment="角色名称，例如客户、客服、主管、管理员",
        ),
        sa.Column(
            "code",
            sa.String(length=50),
            nullable=False,
            comment="角色业务标识，同一租户内唯一",
        ),
        sa.Column(
            "description",
            sa.String(length=255),
            nullable=True,
            comment="角色用途说明",
        ),
        sa.Column(
            "is_system",
            sa.Boolean(),
            server_default=sa.text("FALSE"),
            nullable=False,
            comment="是否为系统预设角色",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
            comment="角色创建时间",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
            comment="角色最后更新时间",
        ),
        sa.UniqueConstraint("tenant_id", "code", name="uq_roles_tenant_code"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_roles_tenant_id"),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_roles_tenant"),
        comment="角色表，保存各租户的角色定义",
    )

    # 4. 权限表
    op.create_table(
        "permissions",
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
            comment="权限唯一 ID，UUID 主键",
        ),
        sa.Column(
            "name",
            sa.String(length=100),
            nullable=False,
            comment="权限名称，例如查看工单、审批退款",
        ),
        sa.Column(
            "code",
            sa.String(length=100),
            nullable=False,
            comment="权限唯一标识，例如 ticket:read",
        ),
        sa.Column(
            "description",
            sa.String(length=255),
            nullable=True,
            comment="权限用途说明",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
            comment="权限创建时间",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code", name="uq_permissions_code"),
        comment="权限表，保存平台统一定义的权限目录",
    )

    # 5. 角色-权限关联表
    op.create_table(
        "role_permissions",
        sa.Column(
            "role_id", sa.UUID(), nullable=False, comment="角色 ID，关联 roles 表"
        ),
        sa.Column(
            "permission_id",
            sa.UUID(),
            nullable=False,
            comment="权限 ID，关联 permissions 表",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
            comment="权限分配时间",
        ),
        sa.PrimaryKeyConstraint("role_id", "permission_id", name="pk_role_permissions"),
        sa.ForeignKeyConstraint(
            ["role_id"], ["roles.id"], name="fk_role_permissions_role"
        ),
        sa.ForeignKeyConstraint(
            ["permission_id"], ["permissions.id"], name="fk_role_permissions_permission"
        ),
        comment="角色权限关联表，记录角色拥有哪些权限",
    )

    # 6. 用户-角色关联表
    op.create_table(
        "user_roles",
        sa.Column("tenant_id", sa.UUID(), nullable=False, comment="所属租户 ID"),
        sa.Column(
            "user_id", sa.UUID(), nullable=False, comment="用户 ID，关联 users 表"
        ),
        sa.Column(
            "role_id", sa.UUID(), nullable=False, comment="角色 ID，关联 roles 表"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
            comment="角色分配时间",
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id", "user_id", "role_id", name="pk_user_roles"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
            name="fk_user_roles_user",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "role_id"],
            ["roles.tenant_id", "roles.id"],
            name="fk_user_roles_role",
        ),
        comment="用户角色关联表，记录租户内用户与角色的分配关系",
    )


def downgrade() -> None:
    """按依赖逆序删除基础表。"""

    op.drop_table("user_roles")
    op.drop_table("role_permissions")
    op.drop_table("permissions")
    op.drop_table("roles")
    op.drop_table("users")
    op.drop_table("tenants")
