"""知识检索 Service。

检索链路全部在数据库边界完成租户与权限过滤：

    tenant_id = 当前可信用户身份
    document.status = active
    document.active_version_id = chunk.version_id
    version.status = completed
    chunk.embedding_model / embedding_dimension = 当前索引空间

绝不先查出所有租户的向量再由 Python 过滤，也不把 tenant_id 暴露给模型。
相似度分数由 pgvector 的余弦距离计算得出，模型无法自行生成。
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.knowledge import embedding as embedding_module
from app.models.knowledge import (
    Document,
    DocumentChunk,
    DocumentStatus,
    DocumentVersion,
    DocumentVersionStatus,
)
from app.services.knowledge_service import READ_PERMISSION
from app.services.permission_service import get_user_permissions

# 引用片段的最大展示长度：太长会撑爆前端气泡，也容易暴露无关上下文。
EXCERPT_MAX_LENGTH = 240


class KnowledgePermissionError(PermissionError):
    """当前用户没有知识库读取权限。"""


@dataclass
class RetrievedChunk:
    """一次检索命中的真实切片。"""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    document_title: str
    content: str
    score: float
    page_number: int | None
    section_title: str | None
    chunk_index: int
    content_hash: str

    def excerpt(self) -> str:
        text = " ".join(self.content.split())
        if len(text) <= EXCERPT_MAX_LENGTH:
            return text
        return text[:EXCERPT_MAX_LENGTH] + "…"

    def to_citation(self) -> dict:
        """构造结构化引用；citation_id 由真实 chunk_id 派生，模型无法伪造。"""

        return {
            "citation_id": f"cit-{self.chunk_id}",
            "document_id": str(self.document_id),
            "document_version_id": str(self.version_id),
            "chunk_id": str(self.chunk_id),
            "document_title": self.document_title,
            "page_number": self.page_number,
            "section_title": self.section_title,
            "excerpt": self.excerpt(),
        }


async def ensure_read_permission(
    db: AsyncSession, *, tenant_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    """检索/引用/下载共用的权限检查。"""

    permissions = await get_user_permissions(db, user_id=user_id, tenant_id=tenant_id)
    if READ_PERMISSION not in permissions:
        raise KnowledgePermissionError("你没有权限检索知识库。")


def _active_chunk_conditions(tenant_id: uuid.UUID):
    """构造「当前生效版本」的 SQL 过滤条件，供检索与引用复核共用。"""

    return (
        DocumentChunk.tenant_id == tenant_id,
        Document.tenant_id == tenant_id,
        DocumentVersion.tenant_id == tenant_id,
        Document.status == DocumentStatus.ACTIVE,
        Document.active_version_id == DocumentChunk.version_id,
        DocumentVersion.status == DocumentVersionStatus.COMPLETED,
        DocumentChunk.embedding_model == settings.ARK_EMBEDDING_MODEL,
        DocumentChunk.embedding_dimension == settings.ARK_EMBEDDING_DIMENSION,
    )


async def search(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    query: str,
    top_k: int | None = None,
    score_threshold: float | None = None,
    provider=None,
) -> list[RetrievedChunk]:
    """执行一次真实向量检索，返回阈值内、去重后的 Top-K 切片。"""

    query = (query or "").strip()
    if not query:
        raise ValueError("检索问题不能为空。")
    await ensure_read_permission(db, tenant_id=tenant_id, user_id=user_id)

    limit = top_k or settings.KNOWLEDGE_TOP_K_DEFAULT
    limit = max(1, min(limit, settings.KNOWLEDGE_TOP_K_MAX))
    threshold = (
        settings.KNOWLEDGE_SCORE_THRESHOLD
        if score_threshold is None
        else score_threshold
    )

    embedding_provider = provider or embedding_module.get_embedding_provider()
    vector = await embedding_provider.embed_query(query)

    # 多取一些候选，给阈值过滤和去重留余量；最终仍只返回 Top-K。
    distance = DocumentChunk.embedding.cosine_distance(vector).label("distance")
    statement = (
        select(DocumentChunk, Document.title, distance)
        .join(
            Document,
            and_(
                Document.id == DocumentChunk.document_id,
                Document.tenant_id == DocumentChunk.tenant_id,
            ),
        )
        .join(
            DocumentVersion,
            and_(
                DocumentVersion.id == DocumentChunk.version_id,
                DocumentVersion.tenant_id == DocumentChunk.tenant_id,
            ),
        )
        .where(*_active_chunk_conditions(tenant_id))
        .order_by(distance)
        .limit(limit * 3)
    )

    rows = (await db.execute(statement)).all()
    results: list[RetrievedChunk] = []
    seen_hashes: set[str] = set()
    for chunk, title, raw_distance in rows:
        score = 1.0 - float(raw_distance)
        if score < threshold:
            continue
        # 同一内容在重叠窗口里可能出现多次，按内容哈希保留最高分的那条。
        if chunk.content_hash in seen_hashes:
            continue
        seen_hashes.add(chunk.content_hash)
        results.append(
            RetrievedChunk(
                chunk_id=chunk.id,
                document_id=chunk.document_id,
                version_id=chunk.version_id,
                document_title=title,
                content=chunk.content,
                score=score,
                page_number=chunk.page_number,
                section_title=chunk.section_title,
                chunk_index=chunk.chunk_index,
                content_hash=chunk.content_hash,
            )
        )
        if len(results) >= limit:
            break
    return results


async def authorized_chunk_ids(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    chunk_ids: list[uuid.UUID],
) -> set[uuid.UUID]:
    """返回当前仍可引用的 Chunk ID。

    历史轨迹展示引用时必须使用当前授权规则重新复核：文档仍为 active、
    该版本仍是生效版本、切片仍属于当前租户，且用户仍有 knowledge:read。
    复核失败的引用只标记为不可访问，不返回其余内容。
    """

    if not chunk_ids:
        return set()
    await ensure_read_permission(db, tenant_id=tenant_id, user_id=user_id)
    rows = (
        await db.execute(
            select(DocumentChunk.id)
            .join(
                Document,
                and_(
                    Document.id == DocumentChunk.document_id,
                    Document.tenant_id == DocumentChunk.tenant_id,
                ),
            )
            .join(
                DocumentVersion,
                and_(
                    DocumentVersion.id == DocumentChunk.version_id,
                    DocumentVersion.tenant_id == DocumentChunk.tenant_id,
                ),
            )
            .where(
                DocumentChunk.id.in_(chunk_ids),
                *_active_chunk_conditions(tenant_id),
            )
        )
    ).scalars().all()
    return set(rows)


async def resolve_citations(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    results: list[RetrievedChunk],
) -> list[dict]:
    """返回引用前再次按数据库复核权限与版本有效性。

    即使检索结果刚生成，也必须重新确认：
    - 切片仍属于当前租户；
    - 文档仍处于 active 且该版本仍是生效版本；
    - 用户仍有 knowledge:read 权限。
    复核不通过的切片不会出现在引用里。
    """

    if not results:
        return []
    await ensure_read_permission(db, tenant_id=tenant_id, user_id=user_id)

    chunk_ids = [item.chunk_id for item in results]
    rows = (
        await db.execute(
            select(DocumentChunk.id)
            .join(
                Document,
                and_(
                    Document.id == DocumentChunk.document_id,
                    Document.tenant_id == DocumentChunk.tenant_id,
                ),
            )
            .join(
                DocumentVersion,
                and_(
                    DocumentVersion.id == DocumentChunk.version_id,
                    DocumentVersion.tenant_id == DocumentChunk.tenant_id,
                ),
            )
            .where(
                DocumentChunk.id.in_(chunk_ids),
                *_active_chunk_conditions(tenant_id),
            )
        )
    ).scalars().all()
    valid_ids = set(rows)

    return [
        item.to_citation() for item in results if item.chunk_id in valid_ids
    ]
