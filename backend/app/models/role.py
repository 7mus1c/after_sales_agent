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
from app.models.permission import Permission

if TYPE_CHECKING:
    from app.models.tenant import Tenant
    from app.models.user import User


class Role(Base):
    """角色 ORM 模型，对应 PostgreSQL 的 roles 表。"""

    __tablename__ = "roles"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="角色唯一 ID，UUID 主键",
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        comment="所属租户 ID，关联 tenants.id",
    )

    name: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        comment="角色名称，例如客户、客服、主管、管理员",
    )

    code: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        comment="角色业务标识，同一租户内唯一",
    )

    description: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        comment="角色用途说明",
    )

    is_system: Mapped[bool] = mapped_column(
        Boolean(),
        nullable=False,
        server_default=text("FALSE"),
        comment="是否为系统预设角色",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        comment="角色创建时间",
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        comment="角色最后更新时间",
    )

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "code",
            name="uq_roles_tenant_code",
        ),
        UniqueConstraint(
            "tenant_id",
            "id",
            name="uq_roles_tenant_id",
        ),
        ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_roles_tenant",
        ),
        {"comment": "角色表，保存各租户的角色定义"},
    )

    # 角色所属租户：多对一
    tenant: Mapped["Tenant"] = relationship(
        back_populates="roles",
    )

    # 拥有该角色的用户：多对多
    users: Mapped[list["User"]] = relationship(
        secondary="user_roles",
        back_populates="roles",
    )

    # 该角色拥有的权限：多对多
    permissions: Mapped[list["Permission"]] = relationship(
        secondary="role_permissions",
        back_populates="roles",
    )
