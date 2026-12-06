"""新增 RAG 知识库：文档、版本、切片、摄取任务与知识检索事件。

Revision ID: f6a1c8d4e2b7
Revises: e5c9a2b7d1f3
"""

import os
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "f6a1c8d4e2b7"
down_revision: str | None = "e5c9a2b7d1f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# 向量维度必须是真实 Endpoint 确认过的固定值。默认 2048 来自对
# doubao-embedding-vision-250615 的真实 Smoke Test；更换模型/接入点时通过
# 环境变量指定并新建迁移，不能在同一列里混入其他模型的向量。
EMBEDDING_DIMENSION = int(os.getenv("KNOWLEDGE_EMBEDDING_DIMENSION", "2048"))

KNOWLEDGE_EVENT_TYPES = (
    "knowledge_search_started",
    "knowledge_search_completed",
    "knowledge_search_failed",
)

OLD_EVENT_TYPES = (
    "status_changed",
    "step_started",
    "step_completed",
    "step_failed",
    "tool_started",
    "tool_completed",
    "tool_failed",
    "approval_requested",
    "approval_resolved",
    "approval_expired",
    "approval_cancelled",
)


def _old_event_type_sql() -> str:
    return ", ".join(f"'{value}'" for value in OLD_EVENT_TYPES)


def _new_event_type_sql() -> str:
    return ", ".join(f"'{value}'" for value in (*OLD_EVENT_TYPES, *KNOWLEDGE_EVENT_TYPES))


def _new_structure_sql() -> str:
    """与 ORM 中的 ck_run_events_event_structure 完全一致的约束表达式。"""

    return (
        "(event_type = 'status_changed' AND status IS NOT NULL "
        "AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NULL AND tool_name IS NULL "
        "AND success IS NULL AND error_type IS NULL "
        "AND approval_id IS NULL "
        "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
        "OR (event_type IN ('step_started', 'step_completed', 'step_failed') "
        "AND status IS NULL AND step_id IS NOT NULL AND step_name IS NOT NULL "
        "AND tool_id IS NULL AND tool_name IS NULL "
        "AND success IS NULL AND error_type IS NULL "
        "AND approval_id IS NULL "
        "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
        "OR (event_type = 'tool_started' "
        "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
        "AND success IS NULL AND error_type IS NULL AND error IS NULL "
        "AND approval_id IS NULL "
        "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
        "OR (event_type = 'tool_completed' "
        "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
        "AND error_type IS NULL AND error IS NULL "
        "AND approval_id IS NULL "
        "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
        "OR (event_type = 'tool_failed' "
        "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
        "AND success IS NULL AND approval_id IS NULL "
        "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
        "OR (event_type IN ('approval_requested', 'approval_resolved', "
        "'approval_expired', 'approval_cancelled') "
        "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NULL AND tool_name IS NULL "
        "AND success IS NULL AND error_type IS NULL AND error IS NULL "
        "AND approval_id IS NOT NULL "
        "AND knowledge_search_id IS NULL AND hit_count IS NULL) "
        "OR (event_type = 'knowledge_search_started' "
        "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NULL AND tool_name IS NULL "
        "AND success IS NULL AND error_type IS NULL AND error IS NULL "
        "AND approval_id IS NULL "
        "AND knowledge_search_id IS NOT NULL AND hit_count IS NULL) "
        "OR (event_type = 'knowledge_search_completed' "
        "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NULL AND tool_name IS NULL "
        "AND success IS NULL AND error_type IS NULL AND error IS NULL "
        "AND approval_id IS NULL "
        "AND knowledge_search_id IS NOT NULL AND hit_count IS NOT NULL "
        "AND hit_count >= 0) "
        "OR (event_type = 'knowledge_search_failed' "
        "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NULL AND tool_name IS NULL "
        "AND success IS NULL AND error_type IS NULL AND error IS NOT NULL "
        "AND approval_id IS NULL "
        "AND knowledge_search_id IS NOT NULL AND hit_count IS NULL)"
    )


def _old_structure_sql() -> str:
    """RAG 之前的约束表达式（downgrade 需要恢复）。"""

    return (
        "(event_type = 'status_changed' AND status IS NOT NULL "
        "AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NULL AND tool_name IS NULL "
        "AND success IS NULL AND error_type IS NULL "
        "AND approval_id IS NULL) "
        "OR (event_type IN ('step_started', 'step_completed', 'step_failed') "
        "AND status IS NULL AND step_id IS NOT NULL AND step_name IS NOT NULL "
        "AND tool_id IS NULL AND tool_name IS NULL "
        "AND success IS NULL AND error_type IS NULL "
        "AND approval_id IS NULL) "
        "OR (event_type = 'tool_started' "
        "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
        "AND success IS NULL AND error_type IS NULL AND error IS NULL "
        "AND approval_id IS NULL) "
        "OR (event_type = 'tool_completed' "
        "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
        "AND error_type IS NULL AND error IS NULL "
        "AND approval_id IS NULL) "
        "OR (event_type = 'tool_failed' "
        "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NOT NULL AND tool_name IS NOT NULL "
        "AND success IS NULL AND approval_id IS NULL) "
        "OR (event_type IN ('approval_requested', 'approval_resolved', "
        "'approval_expired', 'approval_cancelled') "
        "AND status IS NULL AND step_id IS NULL AND step_name IS NULL "
        "AND tool_id IS NULL AND tool_name IS NULL "
        "AND success IS NULL AND error_type IS NULL AND error IS NULL "
        "AND approval_id IS NOT NULL)"
    )


def upgrade() -> None:
    # pgvector 扩展由迁移负责启用，保证全新数据库可以一步迁移到最新结构。
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    # ---------------- agent_runs：引用结构 ----------------
    op.add_column(
        "agent_runs",
        sa.Column(
            "citations",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment="Agent 回答引用的知识片段（后端根据真实检索结果生成）",
        ),
    )

    # ---------------- run_events：知识检索事件 ----------------
    op.add_column(
        "run_events",
        sa.Column(
            "knowledge_search_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="一次知识库检索的稳定 ID；仅 knowledge_search_* 事件有值",
        ),
    )
    op.add_column(
        "run_events",
        sa.Column(
            "hit_count",
            sa.Integer(),
            nullable=True,
            comment="检索命中的切片数量；仅 knowledge_search_completed 事件有值",
        ),
    )
    op.drop_constraint(
        "ck_run_events_event_type", "run_events", type_="check"
    )
    op.create_check_constraint(
        "ck_run_events_event_type",
        "run_events",
        f"event_type IN ({_new_event_type_sql()})",
    )
    op.drop_constraint(
        "ck_run_events_event_structure", "run_events", type_="check"
    )
    op.create_check_constraint(
        "ck_run_events_event_structure",
        "run_events",
        _new_structure_sql(),
    )

    # ---------------- 知识库文档 ----------------
    op.create_table(
        "knowledge_documents",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("mime_type", sa.String(length=150), nullable=False),
        sa.Column("file_size", sa.BigInteger(), nullable=False),
        sa.Column("storage_key", sa.String(length=300), nullable=False),
        sa.Column(
            "category",
            sa.String(length=50),
            nullable=False,
            server_default=sa.text("'policy'"),
        ),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column("active_version_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_kd_tenant"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "created_by"],
            ["users.tenant_id", "users.id"],
            name="fk_kd_creator_tenant",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'active', 'failed', 'archived')",
            name="ck_kd_status",
        ),
        sa.CheckConstraint(
            "category IN ('policy', 'faq', 'manual', 'other')",
            name="ck_kd_category",
        ),
        sa.CheckConstraint("file_size > 0", name="ck_kd_file_size"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_kd_tenant_id"),
        comment="知识库文档表",
    )
    op.create_index(
        "ix_kd_tenant_status",
        "knowledge_documents",
        ["tenant_id", "status", "created_at"],
    )
    op.create_index(
        "ix_kd_tenant_category", "knowledge_documents", ["tenant_id", "category"]
    )

    # ---------------- 文档版本 ----------------
    op.create_table(
        "knowledge_document_versions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("file_hash", sa.String(length=64), nullable=False),
        sa.Column("storage_key", sa.String(length=300), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "chunk_count", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("embedding_model", sa.String(length=100), nullable=True),
        sa.Column("embedding_dimension", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_kdv_tenant"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["knowledge_documents.tenant_id", "knowledge_documents.id"],
            name="fk_kdv_document_tenant",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'completed', 'failed', 'superseded')",
            name="ck_kdv_status",
        ),
        sa.CheckConstraint("version_number > 0", name="ck_kdv_version_number"),
        sa.CheckConstraint("chunk_count >= 0", name="ck_kdv_chunk_count"),
        sa.CheckConstraint(
            "embedding_dimension IS NULL OR embedding_dimension > 0",
            name="ck_kdv_dimension",
        ),
        sa.UniqueConstraint(
            "document_id", "version_number", name="uq_kdv_document_version"
        ),
        sa.UniqueConstraint("tenant_id", "id", name="uq_kdv_tenant_id"),
        comment="知识库文档版本表",
    )
    op.create_index(
        "ix_kdv_document",
        "knowledge_document_versions",
        ["tenant_id", "document_id", "version_number"],
    )

    # ---------------- 文档切片 ----------------
    op.create_table(
        "knowledge_document_chunks",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("page_number", sa.Integer(), nullable=True),
        sa.Column("section_title", sa.String(length=300), nullable=True),
        sa.Column("start_offset", sa.Integer(), nullable=False),
        sa.Column("end_offset", sa.Integer(), nullable=False),
        # 固定维度的向量列：维度来自真实 Endpoint Smoke Test。
        sa.Column("embedding", Vector(EMBEDDING_DIMENSION), nullable=False),
        sa.Column("embedding_model", sa.String(length=100), nullable=False),
        sa.Column("embedding_dimension", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_kdc_tenant"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["knowledge_documents.tenant_id", "knowledge_documents.id"],
            name="fk_kdc_document_tenant",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "version_id"],
            ["knowledge_document_versions.tenant_id", "knowledge_document_versions.id"],
            name="fk_kdc_version_tenant",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("chunk_index >= 0", name="ck_kdc_chunk_index"),
        sa.CheckConstraint("start_offset >= 0", name="ck_kdc_start_offset"),
        sa.CheckConstraint("end_offset > start_offset", name="ck_kdc_offsets"),
        sa.CheckConstraint("embedding_dimension > 0", name="ck_kdc_dimension"),
        sa.UniqueConstraint("version_id", "chunk_index", name="uq_kdc_version_chunk"),
        comment="知识库文档切片与向量表",
    )
    op.create_index(
        "ix_kdc_tenant_version",
        "knowledge_document_chunks",
        ["tenant_id", "version_id"],
    )
    op.create_index(
        "ix_kdc_tenant_document",
        "knowledge_document_chunks",
        ["tenant_id", "document_id"],
    )
    op.create_index(
        "ix_kdc_content_hash",
        "knowledge_document_chunks",
        ["tenant_id", "content_hash"],
    )

    # ---------------- 摄取任务 ----------------
    op.create_table(
        "knowledge_ingestion_tasks",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column(
            "attempts", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "max_attempts", sa.Integer(), nullable=False, server_default=sa.text("3")
        ),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("lease_owner", sa.String(length=200), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "fencing_token", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_kit_tenant"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["knowledge_documents.tenant_id", "knowledge_documents.id"],
            name="fk_kit_document_tenant",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "version_id"],
            ["knowledge_document_versions.tenant_id", "knowledge_document_versions.id"],
            name="fk_kit_version_tenant",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'completed', 'failed', 'cancelled')",
            name="ck_kit_status",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_kit_attempts"),
        sa.CheckConstraint("max_attempts > 0", name="ck_kit_max_attempts"),
        sa.CheckConstraint("fencing_token >= 0", name="ck_kit_fencing_token"),
        sa.UniqueConstraint("version_id", name="uq_kit_version"),
        comment="知识库文档摄取任务表",
    )
    op.create_index(
        "ix_kit_claim", "knowledge_ingestion_tasks", ["status", "next_attempt_at"]
    )

    # ---------------- 权限种子 ----------------
    # 只新增权限定义，并把知识库读取/管理授权给已经拥有工单读取权限的角色：
    # 这样现有租户的管理员/客服上传后即可使用，不需要手工补数据；
    # 后续仍可通过既有 RBAC 管理接口调整。
    op.execute(
        """
        INSERT INTO permissions (id, name, code)
        VALUES (gen_random_uuid(), '知识库读取', 'knowledge:read')
        ON CONFLICT (code) DO NOTHING
        """
    )
    op.execute(
        """
        INSERT INTO permissions (id, name, code)
        VALUES (gen_random_uuid(), '知识库管理', 'knowledge:manage')
        ON CONFLICT (code) DO NOTHING
        """
    )
    op.execute(
        """
        INSERT INTO role_permissions (role_id, permission_id)
        SELECT DISTINCT rp.role_id, p2.id
        FROM role_permissions rp
        JOIN permissions p1 ON p1.id = rp.permission_id AND p1.code = 'ticket:read'
        JOIN permissions p2 ON p2.code IN ('knowledge:read', 'knowledge:manage')
        ON CONFLICT DO NOTHING
        """
    )


def downgrade() -> None:
    # 先解除角色与知识库权限的关联，再删除权限定义，避免外键阻塞。
    op.execute(
        """
        DELETE FROM role_permissions
        WHERE permission_id IN (
            SELECT id FROM permissions WHERE code IN ('knowledge:read', 'knowledge:manage')
        )
        """
    )
    op.execute(
        "DELETE FROM permissions WHERE code IN ('knowledge:read', 'knowledge:manage')"
    )

    op.drop_index("ix_kit_claim", table_name="knowledge_ingestion_tasks")
    op.drop_table("knowledge_ingestion_tasks")
    op.drop_index("ix_kdc_content_hash", table_name="knowledge_document_chunks")
    op.drop_index("ix_kdc_tenant_document", table_name="knowledge_document_chunks")
    op.drop_index("ix_kdc_tenant_version", table_name="knowledge_document_chunks")
    op.drop_table("knowledge_document_chunks")
    op.drop_index("ix_kdv_document", table_name="knowledge_document_versions")
    op.drop_table("knowledge_document_versions")
    op.drop_index("ix_kd_tenant_category", table_name="knowledge_documents")
    op.drop_index("ix_kd_tenant_status", table_name="knowledge_documents")
    op.drop_table("knowledge_documents")

    # 回退事件约束前先清理知识检索事件，否则旧约束无法通过校验。
    op.execute(
        "DELETE FROM run_events WHERE event_type IN "
        "('knowledge_search_started', 'knowledge_search_completed', "
        "'knowledge_search_failed')"
    )
    op.drop_constraint(
        "ck_run_events_event_structure", "run_events", type_="check"
    )
    op.create_check_constraint(
        "ck_run_events_event_structure",
        "run_events",
        _old_structure_sql(),
    )
    op.drop_constraint("ck_run_events_event_type", "run_events", type_="check")
    op.create_check_constraint(
        "ck_run_events_event_type",
        "run_events",
        f"event_type IN ({_old_event_type_sql()})",
    )
    op.drop_column("run_events", "hit_count")
    op.drop_column("run_events", "knowledge_search_id")

    op.drop_column("agent_runs", "citations")
