import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, String, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Ticket(Base):
    """工单 ORM 模型，对应 PostgreSQL 的 tickets 表。"""

    __tablename__ = "tickets"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="工单唯一 ID，UUID 主键",
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        comment="工单所属租户 ID",
    )

    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        comment="提交工单的客户用户 ID",
    )

    assignee_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
        comment="负责处理工单的员工用户 ID，未分配时为空",
    )

    title: Mapped[str] = mapped_column(
        String(200),
        nullable=False,
        comment="工单标题",
    )

    description: Mapped[str] = mapped_column(
        String(5000),
        nullable=False,
        comment="工单详细描述，记录客户反馈的问题",
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        # PostgreSQL 会把 open 当成列名或标识符，而不是字符串。 因此，需要使用单引号包裹。
        server_default=text("'open'"),
        comment="工单状态：open、in_progress、resolved、closed",
    )

    priority: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        # PostgreSQL 会把 medium 当成列名或标识符，而不是字符串。 因此，需要使用单引号包裹。
        server_default=text("'medium'"),
        comment="工单优先级：low、medium、high、urgent",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("NOW()"),
        comment="工单创建时间",
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("NOW()"),
        comment="工单最后更新时间",
    )

    __table_args__ = (
        # 工单必须属于一个真实存在的租户
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_tickets_tenant"),
        # 客户必须属于当前工单的租户
        ForeignKeyConstraint(
            ["tenant_id", "customer_id"],
            ["users.tenant_id", "users.id"],
            name="fk_tickets_customer_tenant",
        ),
        # 处理人必须属于当前工单的租户
        # assignee_id 为 Null 时,表示暂未分配
        ForeignKeyConstraint(
            ["tenant_id", "assignee_id"],
            ["users.tenant_id", "users.id"],
            name="fk_tickets_assignee_tenant",
        ),
        # 状态必须在指定的范围内
        CheckConstraint(
            "status IN ('open', 'in_progress', 'resolved', 'closed')",
            name="ck_tickets_status",
        ),
        # 优先级必须在指定的范围内
        CheckConstraint(
            "priority IN ('low', 'medium', 'high', 'urgent')",
            name="ck_tickets_priority",
        ),
        {"comment": "售后工单表，记录客户问题及其处理状态"},
    )
