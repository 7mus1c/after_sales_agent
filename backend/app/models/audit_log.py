"""统一业务审计日志模型。

设计要点：
1. 只追加：本模型不设 updated_at，Service 层也不提供任何更新 / 删除方法；
2. 业务操作与审计写入共用同一个事务，审计写失败会连带回滚业务变更；
3. 快照只存安全摘要（状态、金额、关联 ID 等），不存密码、Token、
   支付凭据或完整客户个人信息；
4. 租户与操作者通过复合外键绑定，避免出现跨租户的审计行。
"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class AuditResult(StrEnum):
    """审计结果：成功、业务失败、权限拒绝。"""

    SUCCESS = "success"
    FAILURE = "failure"
    DENIED = "denied"


def _sql_in(enum: type[StrEnum]) -> str:
    """把枚举成员渲染成 CHECK 约束用的 IN 列表。"""

    return ", ".join(f"'{member.value}'" for member in enum)


class AuditLog(Base):
    """跨业务域的统一审计记录，只追加不修改。"""

    __tablename__ = "audit_logs"

    id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
        comment="审计记录唯一 ID",
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PgUUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    # 系统触发的动作（Worker 出款、审批过期扫描）没有自然人操作者，允许为空。
    actor_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        nullable=True,
        comment="操作者用户 ID；系统触发时为空",
    )
    action: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        comment="操作类型，例如 refund.created、approval.approved",
    )
    resource_type: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        comment="业务对象类型，例如 refund、approval、ticket",
    )
    resource_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        nullable=True,
        comment="业务对象 ID；批量或系统动作可为空",
    )
    run_id: Mapped[UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        nullable=True,
        comment="关联 Agent Run ID；与 Run 无关时为空",
    )
    result: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default="'success'",
        comment="操作结果：success、failure、denied",
    )
    before_snapshot: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, comment="变更前安全摘要"
    )
    after_snapshot: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, comment="变更后安全摘要"
    )
    # SQLAlchemy 声明类上的 metadata 是保留属性，因此属性名用 audit_metadata，
    # 数据库列名仍然按需求叫 metadata。
    audit_metadata: Mapped[dict | None] = mapped_column(
        "metadata", JSONB, nullable=True, comment="安全的附加信息，禁止存放敏感数据"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="审计创建时间",
    )

    __table_args__ = (
        # 审计行必须属于真实存在的租户。
        ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_audit_logs_tenant"
        ),
        # 有操作者时，操作者必须属于同一租户。
        ForeignKeyConstraint(
            ["tenant_id", "actor_id"],
            ["users.tenant_id", "users.id"],
            name="fk_audit_logs_actor_tenant",
        ),
        # Run 被清理时保留审计行本身，只把关联置空，避免审计随业务数据消失。
        ForeignKeyConstraint(
            ["run_id"],
            ["agent_runs.id"],
            name="fk_audit_logs_run",
            ondelete="SET NULL",
        ),
        CheckConstraint(
            f"result IN ({_sql_in(AuditResult)})", name="ck_audit_logs_result"
        ),
        # 按租户 + 时间倒序分页。
        Index(
            "ix_audit_logs_tenant_created",
            "tenant_id",
            "created_at",
            "id",
        ),
        # 按操作类型过滤。
        Index(
            "ix_audit_logs_tenant_action",
            "tenant_id",
            "action",
            "created_at",
        ),
        # 按操作者过滤。
        Index(
            "ix_audit_logs_tenant_actor",
            "tenant_id",
            "actor_id",
            "created_at",
        ),
        # 按业务对象追溯。
        Index(
            "ix_audit_logs_resource",
            "tenant_id",
            "resource_type",
            "resource_id",
            "created_at",
        ),
        # 从 Run 反查审计。
        Index("ix_audit_logs_run", "run_id", "created_at"),
        {"comment": "统一业务审计日志，只追加不修改"},
    )
