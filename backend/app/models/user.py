import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.user_role import UserRole

if TYPE_CHECKING:
    from app.models.role import Role
    from app.models.tenant import Tenant


class User(Base):
    """用户 ORM 模型，对应 PostgreSQL 的 users 表。"""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="用户唯一 ID，UUID 主键",
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        comment="所属租户 ID，关联 tenants.id",
    )

    username: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        comment="用户登录名称，同一租户内唯一",
    )

    email: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="用户邮箱，同一租户内唯一",
    )

    password: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="用户密码哈希值，只保存经过安全哈希处理的密码，禁止保存明文密码",
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("TRUE"),
        comment="用户是否启用，FALSE 表示禁止登录",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("NOW()"),
        comment="用户创建时间",
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("NOW()"),
        comment="用户最后更新时间",
    )

    __table_args__ = (
        # 同一个租户下，用户名不能重复
        UniqueConstraint(
            "tenant_id",
            "username",
            name="uq_users_tenant_username",
        ),
        # 同一个租户下，邮箱不能重复
        UniqueConstraint(
            "tenant_id",
            "email",
            name="uq_users_tenant_email",
        ),
        # 为 user_roles 的复合外键提供唯一约束
        UniqueConstraint(
            "tenant_id",
            "id",
            name="uq_users_tenant_id",
        ),
        # 用户必须属于一个真实存在的租户
        ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_users_tenant",
        ),
        {"comment": "用户表，保存售后工单 Agent 平台的用户信息"},
    )

    # 用户所属租户：多对一
    tenant: Mapped["Tenant"] = relationship(
        back_populates="users",
    )

    # 用户拥有的角色：多对多
    roles: Mapped[list["Role"]] = relationship(
        secondary=UserRole.__table__,
        back_populates="users",
    )
