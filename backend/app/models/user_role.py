import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKeyConstraint,
    PrimaryKeyConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class UserRole(Base):
    """用户角色 ORM 模型，对应 PostgreSQL 的 user_roles 表。"""

    __tablename__ = "user_roles"

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        comment="所属租户 ID",
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        comment="用户 ID，关联 users 表",
    )

    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        comment="角色 ID，关联 roles 表",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        comment="角色分配时间",
    )

    __table_args__ = (
        # 租户、用户、角色共同组成联合主键
        PrimaryKeyConstraint(
            "tenant_id",
            "user_id",
            "role_id",
            name="pk_user_roles",
        ),
        # 确保用户属于当前租户
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
            name="fk_user_roles_user",
        ),
        # 确保角色属于当前租户
        ForeignKeyConstraint(
            ["tenant_id", "role_id"],
            ["roles.tenant_id", "roles.id"],
            name="fk_user_roles_role",
        ),
        {"comment": "用户角色关联表，记录租户内用户与角色的分配关系"},
    )
