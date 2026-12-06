"""RAG 知识库的持久化模型。

三张核心表描述「文档 → 版本 → 切片」的层级关系：

- knowledge_documents：逻辑文档，记录当前生效版本 active_version_id；
- knowledge_document_versions：文档的每次上传/重建版本；
- knowledge_document_chunks：版本解析后的文本切片与向量。

另有 knowledge_ingestion_tasks 保存异步摄取任务，Worker 通过租约与
fencing_token 保证同一版本不会被并发处理两次。

所有表都带 tenant_id，并通过复合外键把「文档-版本-切片」限制在同一租户内，
权限过滤不依赖 Python 侧的事后检查。
"""

import uuid
from datetime import datetime
from enum import StrEnum

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import settings
from app.db.base import Base


class DocumentStatus(StrEnum):
    """文档级状态。

    pending/processing：还没有可用版本，或首个版本正在处理；
    active：存在可检索的生效版本；
    failed：没有任何可用版本且最近一次处理失败；
    archived：已归档，检索与列表默认排除。
    """

    PENDING = "pending"
    PROCESSING = "processing"
    ACTIVE = "active"
    FAILED = "failed"
    ARCHIVED = "archived"


class DocumentVersionStatus(StrEnum):
    """版本级状态。

    completed 表示该版本已完整写入切片与向量；
    superseded 表示曾经生效、但已被更新版本原子替换（数据保留可追溯）。
    """

    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    SUPERSEDED = "superseded"


class IngestionTaskStatus(StrEnum):
    """摄取任务状态：pending 可领取，processing 表示已被某个 Worker 租用。"""

    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def _in(enum: type[StrEnum]) -> str:
    """把枚举取值渲染成 CHECK 约束里的 SQL IN 列表。"""

    return ", ".join(f"'{member.value}'" for member in enum)


class Document(Base):
    """知识库逻辑文档。"""

    __tablename__ = "knowledge_documents"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="文档唯一 ID",
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    title: Mapped[str] = mapped_column(
        String(300), nullable=False, comment="文档标题（用户可编辑）"
    )
    filename: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="清洗后的原始文件名"
    )
    mime_type: Mapped[str] = mapped_column(
        String(150), nullable=False, comment="上传时声明的 MIME 类型"
    )
    file_size: Mapped[int] = mapped_column(
        BigInteger, nullable=False, comment="文件字节数"
    )
    storage_key: Mapped[str] = mapped_column(
        String(300),
        nullable=False,
        comment="当前版本在本地存储中的相对键，绝不暴露给前端",
    )
    category: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        server_default=text("'policy'"),
        comment="文档分类：policy、faq、manual、other",
    )
    description: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="文档描述"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'pending'"),
        comment="文档状态：pending、processing、active、failed、archived",
    )
    active_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
        comment="当前参与检索的版本 ID；切换在摄取事务内原子完成",
    )
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, comment="上传者用户 ID"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="创建时间",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="最后更新时间",
    )

    __table_args__ = (
        # 文档必须属于真实租户。
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_kd_tenant"),
        # 上传者必须是本租户用户。
        ForeignKeyConstraint(
            ["tenant_id", "created_by"],
            ["users.tenant_id", "users.id"],
            name="fk_kd_creator_tenant",
        ),
        # 生效版本必须属于「当前文档」：三元组外键把 (租户, 文档, 版本) 绑死，
        # 数据库层禁止把别的文档版本设为 active。
        # - use_alter=True：documents 与 versions 互相引用，建表后单独 ALTER；
        # - DEFERRABLE：同一事务内可以先插入/切换版本，再更新 active_version_id。
        ForeignKeyConstraint(
            ["tenant_id", "id", "active_version_id"],
            [
                "knowledge_document_versions.tenant_id",
                "knowledge_document_versions.document_id",
                "knowledge_document_versions.id",
            ],
            name="fk_kd_active_version",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint(
            f"status IN ({_in(DocumentStatus)})", name="ck_kd_status"
        ),
        CheckConstraint(
            "category IN ('policy', 'faq', 'manual', 'other')",
            name="ck_kd_category",
        ),
        CheckConstraint("file_size > 0", name="ck_kd_file_size"),
        # 版本表通过 (tenant_id, document_id) 复合外键引用本表，需要唯一键。
        UniqueConstraint("tenant_id", "id", name="uq_kd_tenant_id"),
        # 列表页按租户 + 状态 + 时间排序。
        Index("ix_kd_tenant_status", "tenant_id", "status", "created_at"),
        Index("ix_kd_tenant_category", "tenant_id", "category"),
        {"comment": "知识库文档表"},
    )


class DocumentVersion(Base):
    """文档的一个具体版本。新版本完成前旧版本保持生效。"""

    __tablename__ = "knowledge_document_versions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="版本唯一 ID",
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, comment="所属文档 ID"
    )
    version_number: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="文档内递增的版本号，从 1 开始"
    )
    file_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="原始文件 SHA-256，用于识别重复内容"
    )
    storage_key: Mapped[str] = mapped_column(
        String(300), nullable=False, comment="该版本文件的存储键"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'pending'"),
        comment="版本状态：pending、processing、completed、failed、superseded",
    )
    error_message: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="失败摘要（不含密钥与原始异常堆栈）"
    )
    chunk_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        server_default=text("0"),
        comment="成功写入的切片数量",
    )
    embedding_model: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="生成该版本向量时使用的模型标识"
    )
    embedding_dimension: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="向量维度；用于阻止不同模型向量混用"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="版本处理完成时间"
    )

    __table_args__ = (
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_kdv_tenant"),
        # 版本必须属于同一租户的文档：跨租户关联在数据库层直接失败。
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["knowledge_documents.tenant_id", "knowledge_documents.id"],
            name="fk_kdv_document_tenant",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            f"status IN ({_in(DocumentVersionStatus)})", name="ck_kdv_status"
        ),
        CheckConstraint("version_number > 0", name="ck_kdv_version_number"),
        CheckConstraint("chunk_count >= 0", name="ck_kdv_chunk_count"),
        CheckConstraint(
            "embedding_dimension IS NULL OR embedding_dimension > 0",
            name="ck_kdv_dimension",
        ),
        # 同一文档内版本号唯一。
        UniqueConstraint(
            "document_id", "version_number", name="uq_kdv_document_version"
        ),
        # 切片表复合外键需要 (tenant_id, id) 唯一。
        UniqueConstraint("tenant_id", "id", name="uq_kdv_tenant_id"),
        # 切片/任务用 (tenant_id, document_id, version_id) 三元组外键，
        # 因此必须提供同形状的唯一键，保证「版本确实属于该文档」。
        UniqueConstraint(
            "tenant_id", "document_id", "id", name="uq_kdv_tenant_document_id"
        ),
        Index("ix_kdv_document", "tenant_id", "document_id", "version_number"),
        {"comment": "知识库文档版本表"},
    )


class DocumentChunk(Base):
    """文档切片及其向量。检索时必须同时命中租户与文档的生效版本。"""

    __tablename__ = "knowledge_document_chunks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="切片唯一 ID",
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, comment="所属文档 ID"
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, comment="所属版本 ID"
    )
    chunk_index: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="版本内切片序号，从 0 开始"
    )
    content: Mapped[str] = mapped_column(
        Text, nullable=False, comment="切片原文"
    )
    content_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="切片内容 SHA-256，用于检索去重"
    )
    # 列名用 metadata 保持与规格一致；SQLAlchemy 声明式基类保留了 metadata
    # 属性，因此 Python 侧属性名改为 chunk_metadata。
    chunk_metadata: Mapped[dict] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
        comment="切片附加元数据（解析器/页码等）",
    )
    page_number: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="来源页码，从 1 开始；无页码时为 NULL"
    )
    section_title: Mapped[str | None] = mapped_column(
        String(300), nullable=True, comment="所属章节标题"
    )
    start_offset: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="切片在规范化全文中的起始字符偏移"
    )
    end_offset: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="切片在规范化全文中的结束字符偏移（不含）"
    )
    embedding: Mapped[list[float]] = mapped_column(
        # 维度来自真实 Endpoint Smoke Test 的固定配置；同一列只允许一个索引空间。
        Vector(settings.ARK_EMBEDDING_DIMENSION),
        nullable=False,
        comment="dense embedding 向量",
    )
    embedding_model: Mapped[str] = mapped_column(
        String(100), nullable=False, comment="向量所属模型标识"
    )
    embedding_dimension: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="向量维度，检索时与当前索引空间比对"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_kdc_tenant"),
        # 切片必须属于同租户文档；文档删除时级联清理切片。
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["knowledge_documents.tenant_id", "knowledge_documents.id"],
            name="fk_kdc_document_tenant",
            ondelete="CASCADE",
        ),
        # 切片必须属于「同租户 + 同文档」的版本：三元组外键保证版本不是
        # 其他文档的，避免出现「文档 A 的切片挂在文档 B 的版本下」的脏数据。
        ForeignKeyConstraint(
            ["tenant_id", "document_id", "version_id"],
            [
                "knowledge_document_versions.tenant_id",
                "knowledge_document_versions.document_id",
                "knowledge_document_versions.id",
            ],
            name="fk_kdc_version_tenant",
            ondelete="CASCADE",
        ),
        CheckConstraint("chunk_index >= 0", name="ck_kdc_chunk_index"),
        CheckConstraint("start_offset >= 0", name="ck_kdc_start_offset"),
        CheckConstraint("end_offset > start_offset", name="ck_kdc_offsets"),
        CheckConstraint("embedding_dimension > 0", name="ck_kdc_dimension"),
        # 同一版本内切片序号唯一：重复执行必须先清理再写入，数据库再做兜底。
        UniqueConstraint("version_id", "chunk_index", name="uq_kdc_version_chunk"),
        # 检索过滤与详情页所需的复合索引。
        Index("ix_kdc_tenant_version", "tenant_id", "version_id"),
        Index("ix_kdc_tenant_document", "tenant_id", "document_id"),
        Index("ix_kdc_content_hash", "tenant_id", "content_hash"),
        {"comment": "知识库文档切片与向量表"},
    )


class KnowledgeIngestionTask(Base):
    """文档摄取任务。一个版本对应一条任务，重复处理复用同一行。"""

    __tablename__ = "knowledge_ingestion_tasks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        comment="任务唯一 ID",
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, comment="所属租户 ID"
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, comment="文档 ID"
    )
    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, comment="需要处理的版本 ID"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default=text("'pending'"),
        comment="任务状态：pending、processing、completed、failed、cancelled",
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), comment="已领取次数"
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("3"), comment="最大领取次数"
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        comment="最早可再次领取时间，用于失败退避",
    )
    lease_owner: Mapped[str | None] = mapped_column(
        String(200), nullable=True, comment="当前租用该任务的 Worker 标识"
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, comment="租约到期时间；过期后其他 Worker 可重新领取"
    )
    # 每次领取递增。旧 Worker 即使恢复执行，也会因令牌不匹配而无法写回。
    fencing_token: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), comment="并发围栏令牌"
    )
    last_error: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="最近一次失败的安全摘要"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_kit_tenant"),
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["knowledge_documents.tenant_id", "knowledge_documents.id"],
            name="fk_kit_document_tenant",
            ondelete="CASCADE",
        ),
        # 任务同样使用三元组外键：document_id 与 version_id 必须是同一文档。
        ForeignKeyConstraint(
            ["tenant_id", "document_id", "version_id"],
            [
                "knowledge_document_versions.tenant_id",
                "knowledge_document_versions.document_id",
                "knowledge_document_versions.id",
            ],
            name="fk_kit_version_tenant",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            f"status IN ({_in(IngestionTaskStatus)})", name="ck_kit_status"
        ),
        CheckConstraint("attempts >= 0", name="ck_kit_attempts"),
        CheckConstraint("max_attempts > 0", name="ck_kit_max_attempts"),
        CheckConstraint("fencing_token >= 0", name="ck_kit_fencing_token"),
        # 一个版本只允许一条任务，重试/重复上传都复用它。
        UniqueConstraint("version_id", name="uq_kit_version"),
        # Worker 按状态与可领取时间扫描。
        Index("ix_kit_claim", "status", "next_attempt_at"),
        {"comment": "知识库文档摄取任务表"},
    )
