import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, String, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.role import Role


class Permission(Base):
    """权限 ORM 模型，对应 PostgreSQL 的 permissions 表。"""

    __tablename__ = "permissions"

    id: Mapped[uuid.UUID] = mapped_column(
        # PostgreSQL UUID 类型
        UUID(as_uuid=True),
        # 主键
        primary_key=True,
        # 数据库自动生成 UUID
        server_default=text("gen_random_uuid()"),
        # 与数据库现有注释保持一致
        comment="权限唯一 ID，UUID 主键",
    )

    name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        comment="权限名称，例如查看工单、审批退款",
    )

    code: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        unique=True,
        comment="权限唯一标识，例如 ticket:read",
    )

    description: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        comment="权限用途说明",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        comment="权限创建时间",
    )

    __table_args__ = ({"comment": "权限表，保存平台统一定义的权限目录"},)

    # 拥有该权限的角色，多对多关系
    roles: Mapped[list["Role"]] = relationship(
        secondary="role_permissions",
        back_populates="permissions",
    )
