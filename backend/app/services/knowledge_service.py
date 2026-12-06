"""知识库文档服务：上传、列表、详情、下载与归档。

事务边界：
- 文件先落盘，再在同一个服务调用里创建 Document/Version/Task 并提交；
- 数据库提交失败时删除刚写入的文件，避免留下孤儿文件；
- 上传 HTTP 成功只代表「文件已保存、任务已排队」，不代表 Embedding 完成。

权限模型（与产品需求保持一致，不做文档级 ACL）：
知识库是 **租户内共享** 的资料库，同一租户中拥有 `knowledge:read` 的用户可以
读取该租户的全部知识文档；`knowledge:manage` 才允许上传、归档与重试。
因此这里不做「按用户/按文档」的额外授权，所有查询以 tenant_id 为唯一边界，
检索、引用、下载与 Agent Tool 复用同一套边界（见 knowledge_retrieval_service）。
如果未来需要文档级授权，必须新增 ACL 表并在 SQL 检索边界过滤，而不是在
API 层做后置过滤。

检索 Service 与 Agent Tool 不直接操作向量 SQL，权限过滤由它们自己的
Service 在数据库边界完成。
"""

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.knowledge.parsing import sanitize_filename, validate_upload
from app.knowledge.storage import LocalFileStorage
from app.models.knowledge import (
    Document,
    DocumentChunk,
    DocumentStatus,
    DocumentVersion,
    DocumentVersionStatus,
    IngestionTaskStatus,
    KnowledgeIngestionTask,
)
from app.services import knowledge_ingestion_service

logger = logging.getLogger(__name__)

# 与 RBAC 权限表里的 code 保持一致。
READ_PERMISSION = "knowledge:read"
MANAGE_PERMISSION = "knowledge:manage"
CATEGORIES = frozenset({"policy", "faq", "manual", "other"})
DOWNLOAD_CHUNK_LIMIT = 500


class KnowledgeConflict(ValueError):
    """文档状态或参数与当前操作冲突。"""


@dataclass
class DocumentDetail:
    """详情页需要的聚合数据。"""

    document: Document
    versions: list[DocumentVersion]
    active_version: DocumentVersion | None
    chunks: list[DocumentChunk]


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _lock_document(
    db: AsyncSession, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> Document | None:
    """按租户锁定文档行，后续写入与版本号分配都在锁内完成。"""

    return await db.scalar(
        select(Document)
        .where(Document.tenant_id == tenant_id, Document.id == document_id)
        .with_for_update()
    )


async def create_document_with_version(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    title: str,
    filename: str,
    mime_type: str,
    file_size: int,
    storage_key: str,
    file_hash: str,
    category: str,
    description: str | None,
) -> tuple[Document, DocumentVersion, KnowledgeIngestionTask]:
    """创建文档、首个版本与摄取任务（不提交事务，由调用方提交）。"""

    document = Document(
        tenant_id=tenant_id,
        title=title,
        filename=filename,
        mime_type=mime_type,
        file_size=file_size,
        storage_key=storage_key,
        category=category,
        description=description,
        status=DocumentStatus.PENDING,
        created_by=user_id,
    )
    db.add(document)
    await db.flush()

    version = DocumentVersion(
        tenant_id=tenant_id,
        document_id=document.id,
        version_number=1,
        file_hash=file_hash,
        storage_key=storage_key,
        status=DocumentVersionStatus.PENDING,
    )
    db.add(version)
    await db.flush()

    task = KnowledgeIngestionTask(
        tenant_id=tenant_id,
        document_id=document.id,
        version_id=version.id,
        status=IngestionTaskStatus.PENDING,
        max_attempts=settings.KNOWLEDGE_INGESTION_MAX_ATTEMPTS,
    )
    db.add(task)
    await db.flush()
    return document, version, task


async def create_version(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    document: Document,
    filename: str,
    mime_type: str,
    file_size: int,
    storage_key: str,
    file_hash: str,
) -> tuple[DocumentVersion, KnowledgeIngestionTask]:
    """为已有文档创建新版本（必须在文档行锁内调用）。"""

    if document.status == DocumentStatus.ARCHIVED:
        raise KnowledgeConflict("已归档文档不能上传新版本。")

    next_number = (
        await db.scalar(
            select(func.coalesce(func.max(DocumentVersion.version_number), 0) + 1).where(
                DocumentVersion.tenant_id == tenant_id,
                DocumentVersion.document_id == document.id,
            )
        )
    ) or 1

    version = DocumentVersion(
        tenant_id=tenant_id,
        document_id=document.id,
        version_number=int(next_number),
        file_hash=file_hash,
        storage_key=storage_key,
        status=DocumentVersionStatus.PENDING,
    )
    db.add(version)
    await db.flush()

    task = KnowledgeIngestionTask(
        tenant_id=tenant_id,
        document_id=document.id,
        version_id=version.id,
        status=IngestionTaskStatus.PENDING,
        max_attempts=settings.KNOWLEDGE_INGESTION_MAX_ATTEMPTS,
    )
    db.add(task)

    # 文件相关展示字段跟随最新上传；旧版本数据与文件保持不变。
    document.filename = filename
    document.mime_type = mime_type
    document.file_size = file_size
    document.storage_key = storage_key
    document.updated_at = _now()
    # 已有生效版本时保持 active，旧版本在切换前继续可检索；
    # 从未成功过的文档才显示 processing。
    if document.active_version_id is None:
        document.status = DocumentStatus.PROCESSING

    await db.flush()
    return version, task


async def upload_new_document(
    db: AsyncSession,
    storage: LocalFileStorage,
    *,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    title: str,
    filename: str,
    mime_type: str | None,
    data: bytes,
    category: str,
    description: str | None,
) -> tuple[Document, DocumentVersion]:
    """上传一份全新文档：校验 → 落盘 → 建记录 → 提交。

    任一步失败都会回滚数据库并删除已写入的文件，保证不会出现
    「文件存在但没有任何数据库记录」的孤儿文件。
    """

    if category not in CATEGORIES:
        raise KnowledgeConflict("未知的文档分类。")
    max_size = settings.KNOWLEDGE_MAX_FILE_SIZE_MB * 1024 * 1024
    extension = validate_upload(data, filename, mime_type, max_size)
    safe_name = sanitize_filename(filename)
    storage_key = storage.new_key(tenant_id, extension)
    await storage.save(storage_key, data)

    try:
        document, version, _ = await create_document_with_version(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            title=title,
            filename=safe_name,
            mime_type=mime_type or "application/octet-stream",
            file_size=len(data),
            storage_key=storage_key,
            file_hash=hashlib.sha256(data).hexdigest(),
            category=category,
            description=description,
        )
        await db.commit()
        return document, version
    except Exception:
        await db.rollback()
        await storage.delete(storage_key)
        raise


async def upload_new_version(
    db: AsyncSession,
    storage: LocalFileStorage,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    filename: str,
    mime_type: str | None,
    data: bytes,
) -> DocumentVersion:
    """为已有文档上传新版本；新版本完成前旧版本继续生效。"""

    max_size = settings.KNOWLEDGE_MAX_FILE_SIZE_MB * 1024 * 1024
    extension = validate_upload(data, filename, mime_type, max_size)
    safe_name = sanitize_filename(filename)
    storage_key = storage.new_key(tenant_id, extension)
    await storage.save(storage_key, data)

    try:
        document = await _lock_document(db, tenant_id, document_id)
        if document is None:
            raise KnowledgeConflict("文档不存在。")
        version, _ = await create_version(
            db,
            tenant_id=tenant_id,
            document=document,
            filename=safe_name,
            mime_type=mime_type or "application/octet-stream",
            file_size=len(data),
            storage_key=storage_key,
            file_hash=hashlib.sha256(data).hexdigest(),
        )
        await db.commit()
        return version
    except Exception:
        await db.rollback()
        await storage.delete(storage_key)
        raise


async def list_documents(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    page: int,
    page_size: int,
    status: str | None = None,
    category: str | None = None,
    keyword: str | None = None,
) -> tuple[list[tuple[Document, int | None, int]], int]:
    """分页列出当前租户的文档。

    返回 (文档, 生效版本号, 生效版本切片数) 与总数；
    archived 文档默认不出现在列表里，只有显式筛选 archived 时才返回。
    """

    conditions = [Document.tenant_id == tenant_id]
    if status:
        conditions.append(Document.status == status)
    else:
        conditions.append(Document.status != DocumentStatus.ARCHIVED)
    if category:
        conditions.append(Document.category == category)
    if keyword:
        pattern = f"%{keyword}%"
        conditions.append(
            or_(Document.title.ilike(pattern), Document.filename.ilike(pattern))
        )

    total = await db.scalar(
        select(func.count()).select_from(Document).where(*conditions)
    )
    documents = list(
        await db.scalars(
            select(Document)
            .where(*conditions)
            .order_by(Document.created_at.desc(), Document.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )

    active_ids = [
        document.active_version_id
        for document in documents
        if document.active_version_id is not None
    ]
    chunk_counts: dict[uuid.UUID, tuple[int, int]] = {}
    if active_ids:
        rows = await db.execute(
            select(
                DocumentVersion.id,
                DocumentVersion.version_number,
                DocumentVersion.chunk_count,
            ).where(
                DocumentVersion.tenant_id == tenant_id,
                DocumentVersion.id.in_(active_ids),
            )
        )
        chunk_counts = {row[0]: (row[1], row[2]) for row in rows}

    return [
        (
            document,
            *chunk_counts.get(document.active_version_id, (None, 0)),
        )
        for document in documents
    ], int(total or 0)


async def get_document(
    db: AsyncSession, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> Document | None:
    """按租户读取文档；跨租户访问返回 None（API 统一转 404）。"""

    return await db.scalar(
        select(Document).where(
            Document.tenant_id == tenant_id, Document.id == document_id
        )
    )


async def get_document_detail(
    db: AsyncSession, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> DocumentDetail | None:
    """读取文档详情、全部版本与生效版本的切片。"""

    document = await get_document(db, tenant_id, document_id)
    if document is None:
        return None

    versions = list(
        await db.scalars(
            select(DocumentVersion)
            .where(
                DocumentVersion.tenant_id == tenant_id,
                DocumentVersion.document_id == document_id,
            )
            .order_by(DocumentVersion.version_number.desc())
        )
    )
    active_version = next(
        (
            version
            for version in versions
            if version.id == document.active_version_id
        ),
        None,
    )
    chunks: list[DocumentChunk] = []
    if active_version is not None:
        chunks = list(
            await db.scalars(
                select(DocumentChunk)
                .where(
                    DocumentChunk.tenant_id == tenant_id,
                    DocumentChunk.version_id == active_version.id,
                )
                .order_by(DocumentChunk.chunk_index)
                .limit(DOWNLOAD_CHUNK_LIMIT)
            )
        )
    return DocumentDetail(
        document=document,
        versions=versions,
        active_version=active_version,
        chunks=chunks,
    )


async def get_version_for_download(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    version_id: uuid.UUID | None,
) -> tuple[Document, DocumentVersion] | None:
    """解析下载目标：默认当前生效版本，也可以指定有权限的历史版本。"""

    document = await get_document(db, tenant_id, document_id)
    if document is None:
        return None
    target_id = version_id or document.active_version_id
    if target_id is not None:
        version = await db.scalar(
            select(DocumentVersion).where(
                DocumentVersion.tenant_id == tenant_id,
                DocumentVersion.document_id == document_id,
                DocumentVersion.id == target_id,
            )
        )
    else:
        # 还没有生效版本（首个版本处理中/失败）时，允许下载最新上传的原始文件。
        version = await db.scalar(
            select(DocumentVersion)
            .where(
                DocumentVersion.tenant_id == tenant_id,
                DocumentVersion.document_id == document_id,
            )
            .order_by(DocumentVersion.version_number.desc())
            .limit(1)
        )
    if version is None:
        return None
    return document, version


async def archive_document(
    db: AsyncSession, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> Document | None:
    """归档文档：立即退出检索，但保留版本、切片与原始文件以便追溯。

    归档与 Worker 的完成写回存在竞态，这里用「文档行锁 + 同事务取消任务」解决：

    1. 先锁文档行，Worker 的最终写回也先锁同一行，两者只能串行执行；
    2. 在同一个事务里把该文档 pending/processing 的摄取任务置为 cancelled，
       并清空租约，Worker 之后的写回会因状态校验失败而放弃；
    3. 归档事务先提交时，Worker 拿到锁后看到 archived，不会写切片、不会切换
       active_version_id、也不会把状态改回 active；
    4. Worker 的写回事务先提交时，文档已经是 active，随后归档再把它置为
       archived（保留 active_version_id 便于追溯），检索仍会排除它。

    最终结果由数据库行锁与事务提交顺序唯一确定，不存在「归档后复活」。
    """

    document = await _lock_document(db, tenant_id, document_id)
    if document is None:
        return None

    # 幂等：即使已经是 archived，也再取消一次可能残留的未完成任务。
    already_archived = document.status == DocumentStatus.ARCHIVED
    document.status = DocumentStatus.ARCHIVED
    document.updated_at = _now()
    cancelled = await knowledge_ingestion_service.cancel_tasks_for_document(
        db, tenant_id=tenant_id, document_id=document_id
    )
    await db.commit()

    if not already_archived and cancelled:
        # 只记录数量，不输出任务内容，便于排查「归档时仍有任务在跑」。
        logger.info("归档文档 %s 时取消了 %s 条摄取任务。", document_id, cancelled)
    return document


async def retry_version(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
) -> DocumentVersion | None:
    """重新处理失败版本：重置任务并重新排队，不创建新版本。"""

    document = await _lock_document(db, tenant_id, document_id)
    if document is None:
        return None
    # 已归档文档不能重新排队：否则任务会被重新激活，Worker 还要白跑一次。
    if document.status == DocumentStatus.ARCHIVED:
        raise KnowledgeConflict("已归档文档不能重新处理，请先解除归档。")
    version = await db.scalar(
        select(DocumentVersion)
        .where(
            DocumentVersion.tenant_id == tenant_id,
            DocumentVersion.document_id == document_id,
            DocumentVersion.id == version_id,
        )
        .with_for_update()
    )
    if version is None:
        return None
    if version.status != DocumentVersionStatus.FAILED:
        raise KnowledgeConflict("只有失败的版本可以重新处理。")

    task = await db.scalar(
        select(KnowledgeIngestionTask)
        .where(
            KnowledgeIngestionTask.tenant_id == tenant_id,
            KnowledgeIngestionTask.version_id == version_id,
        )
        .with_for_update()
    )
    if task is not None:
        task.status = IngestionTaskStatus.PENDING
        task.attempts = 0
        task.next_attempt_at = _now()
        task.lease_owner = None
        task.lease_expires_at = None
        task.last_error = None
        task.updated_at = _now()

    version.status = DocumentVersionStatus.PENDING
    version.error_message = None
    if document.active_version_id is None:
        document.status = DocumentStatus.PROCESSING
    document.updated_at = _now()
    await db.commit()
    return version


async def mark_document_status_if_no_active(
    db: AsyncSession, document_id: uuid.UUID, status: DocumentStatus
) -> None:
    """没有生效版本时同步文档状态（不覆盖已有可用版本）。"""

    await db.execute(
        update(Document)
        .where(
            Document.id == document_id,
            Document.active_version_id.is_(None),
        )
        .values(status=status, updated_at=func.clock_timestamp())
    )
