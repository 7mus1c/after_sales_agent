import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, String, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.role import Role
    from app.models.user import User


class Tenant(Base):
    """租户 ORM 模型，对应 PostgreSQL 的 tenants 表。"""

    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="租户唯一 ID，UUID 主键",
    )

    name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        comment="企业名称",
    )

    code: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        unique=True,
        comment="企业唯一业务标识，不允许重复",
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("TRUE"),
        comment="租户是否启用，FALSE 表示租户被禁用",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("NOW()"),
        comment="租户创建时间",
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("NOW()"),
        comment="租户最后更新时间",
    )

    __table_args__ = ({"comment": "租户表，保存使用售后工单 Agent 平台的企业信息"},)

    # 一个租户可以拥有多个用户：一对多
    users: Mapped[list["User"]] = relationship(
        back_populates="tenant",
    )

    # 一个租户可以拥有多个角色：一对多
    roles: Mapped[list["Role"]] = relationship(
        back_populates="tenant",
    )
