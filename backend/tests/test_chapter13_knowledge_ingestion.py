"""第十三章：知识库摄取、切片、检索与版本切换的后端测试。

测试使用真实 PostgreSQL + pgvector；Embedding 使用确定性的 Fake Provider，
不把 Fake 结果当作真实 Ark 验收（真实 Smoke Test 在单独测试中执行）。
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.knowledge.chunking import chunk_document
from app.knowledge.embedding import FakeEmbeddingProvider
from app.knowledge.parsing import (
    DocumentParseError,
    UploadValidationError,
    parse_document,
    validate_upload,
)
from app.knowledge.storage import LocalFileStorage, StorageError
from app.models.knowledge import (
    Document,
    DocumentChunk,
    DocumentStatus,
    DocumentVersion,
    DocumentVersionStatus,
    IngestionTaskStatus,
    KnowledgeIngestionTask,
)
from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.tenant import Tenant
from app.models.user import User
from app.models.user_role import UserRole
from app.services import knowledge_ingestion_service, knowledge_retrieval_service
from app.services import knowledge_service
from app.workers import knowledge_ingestion as worker
from tests.fixtures.database import TestSessionLocal

POLICY_TEXT = (
    "退款政策\n\n"
    "商品签收后 7 天内，商品完好且不影响二次销售的，可以申请无理由退货。\n"
    "定制商品、生鲜食品和已拆封的个人护理用品不支持无理由退货。\n"
    "退款将在审核通过后 3 个工作日内原路退回。\n"
    "换货政策\n\n"
    "因商品质量问题需要换货的，请在签收后 15 天内联系客服并提供照片凭证。\n"
    "换货商品需保持包装完整，赠品需要一并寄回。\n"
)


def _provider() -> FakeEmbeddingProvider:
    return FakeEmbeddingProvider(dimension=settings.ARK_EMBEDDING_DIMENSION)


async def _create_tenant_with_knowledge_user(prefix: str) -> dict:
    """创建第二个租户与拥有知识库权限的用户，用于多租户隔离测试。"""

    async with TestSessionLocal() as db:
        tenant = Tenant(name=f"知识库测试-{prefix}", code=f"kb-{prefix}-{uuid.uuid4().hex[:8]}")
        db.add(tenant)
        await db.flush()
        role = Role(tenant_id=tenant.id, name="知识库客服", code="knowledge_agent")
        db.add(role)
        await db.flush()
        permission_ids = []
        for code in (
            "ticket:read",
            "knowledge:read",
            "knowledge:manage",
        ):
            permission = await db.scalar(select(Permission).where(Permission.code == code))
            if permission is None:
                permission = Permission(name=code, code=code)
                db.add(permission)
                await db.flush()
            permission_ids.append(permission.id)
        for permission_id in permission_ids:
            db.add(RolePermission(role_id=role.id, permission_id=permission_id))
        user = User(
            tenant_id=tenant.id,
            username=f"kb_{prefix}",
            email=f"kb_{prefix}@example.com",
            password="not-used",
            is_active=True,
        )
        db.add(user)
        await db.flush()
        db.add(UserRole(tenant_id=tenant.id, user_id=user.id, role_id=role.id))
        await db.commit()
        return {"tenant_id": tenant.id, "user_id": user.id, "role_id": role.id}


@pytest.fixture
def fake_provider():
    return _provider()


@pytest.fixture
def storage(tmp_path):
    return LocalFileStorage(tmp_path / "knowledge")


@pytest.fixture(autouse=True)
def worker_env(monkeypatch, storage):
    """让 Worker 使用测试库、临时存储与 Fake Provider。"""

    monkeypatch.setattr(worker, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(worker, "get_storage", lambda: storage)
    monkeypatch.setattr(
        knowledge_retrieval_service.embedding_module,
        "get_embedding_provider",
        lambda: _provider(),
    )


async def _upload(
    test_tenant,
    test_agent,
    storage,
    *,
    content: str = POLICY_TEXT,
    filename: str = "policy.txt",
) -> tuple[Document, DocumentVersion, KnowledgeIngestionTask]:
    async with TestSessionLocal() as db:
        document, version = await knowledge_service.upload_new_document(
            db,
            storage,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            title="售后政策",
            filename=filename,
            mime_type="text/plain",
            data=content.encode("utf-8"),
            category="policy",
            description="测试政策文档",
        )
        task = await db.scalar(
            select(KnowledgeIngestionTask).where(
                KnowledgeIngestionTask.version_id == version.id
            )
        )
        return document, version, task


async def _claim_and_process(task_id, provider):
    async with TestSessionLocal.begin() as db:
        task = await knowledge_ingestion_service.claim_next_task(
            db, lease_owner="pytest-worker", lease_seconds=60
        )
        assert task is not None
        assert task.id == task_id
    await worker.process_task(task, provider)
    return task


async def _reload_document(document_id) -> tuple[Document, list[DocumentVersion]]:
    async with TestSessionLocal() as db:
        document = await db.get(Document, document_id)
        versions = list(
            await db.scalars(
                select(DocumentVersion)
                .where(DocumentVersion.document_id == document_id)
                .order_by(DocumentVersion.version_number)
            )
        )
        return document, versions


async def _first_chunk_content(version_id) -> str:
    """取该版本首个切片原文，作为 Fake Provider 下的确定性查询。"""

    async with TestSessionLocal() as db:
        content = await db.scalar(
            select(DocumentChunk.content)
            .where(DocumentChunk.version_id == version_id)
            .order_by(DocumentChunk.chunk_index)
            .limit(1)
        )
    assert content
    return content


async def test_parse_and_chunk_txt_preserves_section_and_offsets():
    """TXT 解析能识别标题，切片保留章节、页码与原文偏移。"""

    parsed = parse_document(POLICY_TEXT.encode(), "policy.txt", "text/plain")
    drafts = chunk_document(parsed, chunk_size=120, chunk_overlap=20)

    assert parsed.full_text.startswith("退款政策")
    assert drafts, "应当生成至少一个切片"
    assert drafts[0].section_title == "退款政策"
    for draft in drafts:
        assert draft.content
        assert draft.end_offset > draft.start_offset
        # 偏移必须能在规范化全文中还原为同一段文本。
        assert draft.content in parsed.full_text


async def test_parse_markdown_and_docx():
    """Markdown 标题与 DOCX 段落都可以被解析。"""

    markdown = "# 退款政策\n\n签收后 7 天内可申请退货。\n\n## 换货\n\n15 天内可换货。\n"
    parsed = parse_document(markdown.encode(), "policy.md", "text/markdown")
    assert any(block.section_title == "退款政策" for block in parsed.blocks)

    from docx import Document as DocxDocument

    doc = DocxDocument()
    doc.add_heading("售后时效", level=1)
    doc.add_paragraph("退款审核通过后 3 个工作日内到账。")
    buffer = __import__("io").BytesIO()
    doc.save(buffer)
    parsed_docx = parse_document(
        buffer.getvalue(),
        "policy.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    assert "3 个工作日" in parsed_docx.full_text
    assert any(block.section_title == "售后时效" for block in parsed_docx.blocks)


async def test_validate_upload_rejects_invalid_files():
    """空文件、非法扩展名、伪造 PDF 与超限文件必须被拒绝。"""

    with pytest.raises(UploadValidationError):
        validate_upload(b"", "a.txt", "text/plain", 1024)
    with pytest.raises(UploadValidationError):
        validate_upload(b"hello", "a.exe", "application/octet-stream", 1024)
    with pytest.raises(UploadValidationError):
        validate_upload(b"not a pdf", "a.pdf", "application/pdf", 1024)
    with pytest.raises(UploadValidationError):
        validate_upload(b"x" * 20, "a.txt", "text/plain", 10)
    # 扫描版 PDF 没有文本，解析阶段明确报错而不是写入空知识。
    with pytest.raises(DocumentParseError):
        parse_document(b"%PDF-1.4\n%fake", "a.pdf", "application/pdf")


async def test_storage_rejects_path_traversal(storage):
    """storage_key 只允许服务端生成的安全形状。"""

    with pytest.raises(StorageError):
        storage.path_for_download("../../etc/passwd")
    with pytest.raises(StorageError):
        storage.path_for_download("/tmp/x.txt")
    with pytest.raises(StorageError):
        storage.path_for_download(f"{uuid.uuid4()}/../../x.txt")


async def test_ingestion_writes_chunks_and_activates_version(
    test_tenant, test_agent, storage, fake_provider
):
    """上传 → 领取 → 解析 → 切片 → Embedding → 原子切换的完整链路。"""

    document, version, task = await _upload(test_tenant, test_agent, storage)
    assert document.status == DocumentStatus.PENDING
    assert task.status == IngestionTaskStatus.PENDING

    await _claim_and_process(task.id, fake_provider)

    document, versions = await _reload_document(document.id)
    assert document.status == DocumentStatus.ACTIVE
    assert document.active_version_id == version.id
    assert versions[0].status == DocumentVersionStatus.COMPLETED
    assert versions[0].chunk_count > 0
    assert versions[0].embedding_dimension == settings.ARK_EMBEDDING_DIMENSION

    async with TestSessionLocal() as db:
        chunks = list(
            await db.scalars(
                select(DocumentChunk).where(DocumentChunk.version_id == version.id)
            )
        )
        task = await db.get(KnowledgeIngestionTask, task.id)
    assert len(chunks) == versions[0].chunk_count
    assert all(chunk.tenant_id == test_tenant["id"] for chunk in chunks)
    assert all(len(chunk.embedding) == settings.ARK_EMBEDDING_DIMENSION for chunk in chunks)
    assert task.status == IngestionTaskStatus.COMPLETED


async def test_retrieval_returns_real_chunks_and_citations(
    test_tenant, test_agent, storage, fake_provider
):
    """检索返回真实切片与真实分数，引用对应数据库记录。"""

    document, version, task = await _upload(test_tenant, test_agent, storage)
    await _claim_and_process(task.id, fake_provider)
    query = await _first_chunk_content(version.id)

    async with TestSessionLocal() as db:
        results = await knowledge_retrieval_service.search(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            query=query,
            top_k=5,
            provider=fake_provider,
        )
        assert results, "应命中真实切片"
        citations = await knowledge_retrieval_service.resolve_citations(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            results=results,
        )
        chunk_ids = {
            row[0]
            for row in await db.execute(
                select(DocumentChunk.id).where(DocumentChunk.version_id == version.id)
            )
        }

    assert citations
    assert all(item["chunk_id"] in {str(chunk_id) for chunk_id in chunk_ids} for item in citations)
    assert all(0 <= item.score <= 1 for item in results)
    assert results[0].document_id == document.id
    assert citations[0]["document_title"] == "售后政策"


async def test_retrieval_is_tenant_isolated(
    test_tenant, test_agent, storage, fake_provider
):
    """租户 B 无法检索、下载或引用租户 A 的文档。"""

    document, version, task = await _upload(test_tenant, test_agent, storage)
    await _claim_and_process(task.id, fake_provider)
    other = await _create_tenant_with_knowledge_user("other")

    async with TestSessionLocal() as db:
        results = await knowledge_retrieval_service.search(
            db,
            tenant_id=other["tenant_id"],
            user_id=other["user_id"],
            query="退款政策",
            provider=fake_provider,
        )
        detail = await knowledge_service.get_document_detail(
            db, other["tenant_id"], document.id
        )
        download = await knowledge_service.get_version_for_download(
            db, other["tenant_id"], document.id, None
        )

    assert results == []
    assert detail is None
    assert download is None


async def test_permission_denied_without_knowledge_read(test_tenant, test_agent, storage, fake_provider):
    """没有 knowledge:read 的用户不能检索。"""

    _, _, task = await _upload(test_tenant, test_agent, storage)
    await _claim_and_process(task.id, fake_provider)

    async with TestSessionLocal() as db:
        with pytest.raises(PermissionError):
            await knowledge_retrieval_service.search(
                db,
                tenant_id=test_tenant["id"],
                user_id=uuid.uuid4(),  # 不存在/无角色的用户
                query="退款政策",
                provider=fake_provider,
            )


async def test_new_version_failure_keeps_old_version_active(
    test_tenant, test_agent, storage, fake_provider
):
    """新版本 Embedding 失败时，旧版本继续可检索。"""

    document, v1, task1 = await _upload(test_tenant, test_agent, storage)
    await _claim_and_process(task1.id, fake_provider)

    # 上传新版本，并让 Provider 一直失败。
    async with TestSessionLocal() as db:
        v2 = await knowledge_service.upload_new_version(
            db,
            storage,
            tenant_id=test_tenant["id"],
            document_id=document.id,
            filename="policy-v2.txt",
            mime_type="text/plain",
            data=(POLICY_TEXT + "\n新增条款：退货运费由责任方承担。").encode(),
        )
        task2 = await db.scalar(
            select(KnowledgeIngestionTask).where(KnowledgeIngestionTask.version_id == v2.id)
        )

    failing = _provider()
    failing.fail_times = 10
    await _claim_and_process(task2.id, failing)

    document, versions = await _reload_document(document.id)
    assert document.active_version_id == v1.id
    assert document.status == DocumentStatus.ACTIVE
    v2_row = next(item for item in versions if item.id == v2.id)
    assert v2_row.status == DocumentVersionStatus.PENDING

    query = await _first_chunk_content(v1.id)
    async with TestSessionLocal() as db:
        results = await knowledge_retrieval_service.search(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            query=query,
            provider=fake_provider,
        )
    assert results
    assert all(item.version_id == v1.id for item in results)


async def test_new_version_success_switches_atomically(
    test_tenant, test_agent, storage, fake_provider
):
    """新版本成功后原子切换：旧版本 superseded、数据保留。"""

    document, v1, task1 = await _upload(test_tenant, test_agent, storage)
    await _claim_and_process(task1.id, fake_provider)

    async with TestSessionLocal() as db:
        v2 = await knowledge_service.upload_new_version(
            db,
            storage,
            tenant_id=test_tenant["id"],
            document_id=document.id,
            filename="policy-v2.txt",
            mime_type="text/plain",
            data=(POLICY_TEXT + "\n新增条款：退货运费由责任方承担。").encode(),
        )
        task2 = await db.scalar(
            select(KnowledgeIngestionTask).where(KnowledgeIngestionTask.version_id == v2.id)
        )
    await _claim_and_process(task2.id, fake_provider)

    document, versions = await _reload_document(document.id)
    statuses = {item.id: item.status for item in versions}
    assert document.active_version_id == v2.id
    assert statuses[v1.id] == DocumentVersionStatus.SUPERSEDED
    assert statuses[v2.id] == DocumentVersionStatus.COMPLETED

    async with TestSessionLocal() as db:
        # 旧版本切片没有删除，只是不再参与检索。
        old_chunks = await db.scalar(
            select(func.count())
            .select_from(DocumentChunk)
            .where(DocumentChunk.version_id == v1.id)
        )
    query = await _first_chunk_content(v2.id)
    async with TestSessionLocal() as db:
        results = await knowledge_retrieval_service.search(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            query=query,
            provider=fake_provider,
        )
    assert old_chunks > 0
    assert results
    assert all(item.version_id == v2.id for item in results)


async def test_reprocessing_is_idempotent(
    test_tenant, test_agent, storage, fake_provider
):
    """重复处理同一版本不会重复写入切片。"""

    _, version, task = await _upload(test_tenant, test_agent, storage)
    await _claim_and_process(task.id, fake_provider)

    async with TestSessionLocal() as db:
        first_count = await db.scalar(
            select(func.count())
            .select_from(DocumentChunk)
            .where(DocumentChunk.version_id == version.id)
        )
        row = await db.get(KnowledgeIngestionTask, task.id)
        row.status = IngestionTaskStatus.PENDING
        row.attempts = 0
        row.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()
    await _claim_and_process(task.id, fake_provider)

    async with TestSessionLocal() as db:
        second_count = await db.scalar(
            select(func.count())
            .select_from(DocumentChunk)
            .where(DocumentChunk.version_id == version.id)
        )
    assert first_count == second_count


async def test_wrong_embedding_dimension_fails_version(
    test_tenant, test_agent, storage
):
    """维度不匹配时版本失败，绝不写入错误索引空间。"""

    document, version, task = await _upload(test_tenant, test_agent, storage)
    await _claim_and_process(task.id, FakeEmbeddingProvider(dimension=8))

    document, versions = await _reload_document(document.id)
    assert document.active_version_id is None
    assert document.status == DocumentStatus.FAILED
    assert versions[0].status in (
        DocumentVersionStatus.PENDING,
        DocumentVersionStatus.FAILED,
    )


async def test_empty_document_fails_version(test_tenant, test_agent, storage, fake_provider):
    """没有可索引文本的文档不能被标记成功。"""

    document, version, task = await _upload(
        test_tenant, test_agent, storage, content="   \n\n  ", filename="empty.txt"
    )
    await _claim_and_process(task.id, fake_provider)

    document, versions = await _reload_document(document.id)
    assert document.active_version_id is None
    assert versions[0].status in (
        DocumentVersionStatus.PENDING,
        DocumentVersionStatus.FAILED,
    )
    async with TestSessionLocal() as db:
        chunks = await db.scalar(
            select(func.count())
            .select_from(DocumentChunk)
            .where(DocumentChunk.version_id == version.id)
        )
    assert chunks == 0


async def test_orphan_file_removed_when_database_fails(
    test_tenant, test_agent, storage, monkeypatch
):
    """数据库提交失败时，已写入的文件必须被删除。"""

    async def boom(*args, **kwargs):
        raise RuntimeError("数据库提交失败")

    monkeypatch.setattr(
        knowledge_service, "create_document_with_version", boom
    )
    with pytest.raises(RuntimeError):
        async with TestSessionLocal() as db:
            await knowledge_service.upload_new_document(
                db,
                storage,
                tenant_id=test_tenant["id"],
                user_id=test_agent["id"],
                title="孤儿文件",
                filename="orphan.txt",
                mime_type="text/plain",
                data=POLICY_TEXT.encode(),
                category="policy",
                description=None,
            )
    files = [path for path in storage.root.rglob("*") if path.is_file()]
    assert files == []


async def test_lease_expiry_allows_reclaim_and_old_worker_cannot_write(
    test_tenant, test_agent, storage, fake_provider
):
    """Worker 崩溃后租约过期可被重新领取；旧 fencing_token 无法写回。"""

    _, version, task = await _upload(test_tenant, test_agent, storage)
    async with TestSessionLocal.begin() as db:
        first = await knowledge_ingestion_service.claim_next_task(
            db, lease_owner="worker-a", lease_seconds=60
        )
        assert first is not None
        first_token = first.fencing_token

    # 模拟 Worker A 崩溃：租约过期。
    async with TestSessionLocal.begin() as db:
        row = await db.get(KnowledgeIngestionTask, task.id)
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)

    async with TestSessionLocal.begin() as db:
        second = await knowledge_ingestion_service.claim_next_task(
            db, lease_owner="worker-b", lease_seconds=60
        )
        assert second is not None and second.id == task.id
        assert second.fencing_token == first_token + 1
        # 旧 Worker 的令牌已失效，完成写回必须失败。
        stale_completed = await knowledge_ingestion_service.complete_task(
            db, first, fencing_token=first_token
        )
        assert stale_completed is False

    await worker.process_task(second, fake_provider)

    async with TestSessionLocal() as db:
        refreshed = await db.get(KnowledgeIngestionTask, task.id)
        chunks = await db.scalar(
            select(func.count())
            .select_from(DocumentChunk)
            .where(DocumentChunk.version_id == version.id)
        )
    assert refreshed.status == IngestionTaskStatus.COMPLETED
    assert chunks > 0


async def test_retrieval_filters_other_embedding_models(
    test_tenant, test_agent, storage, fake_provider
):
    """混入其他模型标识的向量不能进入当前检索结果。"""

    _, version, task = await _upload(test_tenant, test_agent, storage)
    await _claim_and_process(task.id, fake_provider)
    query = await _first_chunk_content(version.id)

    async with TestSessionLocal() as db:
        from sqlalchemy import update

        await db.execute(
            update(DocumentChunk)
            .where(DocumentChunk.version_id == version.id)
            .values(embedding_model="another-embedding-model")
        )
        await db.commit()

    async with TestSessionLocal() as db:
        results = await knowledge_retrieval_service.search(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            query=query,
            provider=fake_provider,
        )
    assert results == []


async def test_citations_are_revalidated_before_returning(
    test_tenant, test_agent, storage, fake_provider
):
    """归档后，同一批检索结果不能再作为引用返回。"""

    document, version, task = await _upload(test_tenant, test_agent, storage)
    await _claim_and_process(task.id, fake_provider)
    query = await _first_chunk_content(version.id)

    async with TestSessionLocal() as db:
        results = await knowledge_retrieval_service.search(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            query=query,
            provider=fake_provider,
        )
        assert await knowledge_retrieval_service.resolve_citations(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            results=results,
        )

    async with TestSessionLocal() as db:
        await knowledge_service.archive_document(db, test_tenant["id"], document.id)
        citations = await knowledge_retrieval_service.resolve_citations(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            results=results,
        )
    assert citations == []


async def test_archive_removes_document_from_retrieval(
    test_tenant, test_agent, storage, fake_provider
):
    """归档后文档不再参与检索，但版本与切片保留。"""

    document, version, task = await _upload(test_tenant, test_agent, storage)
    await _claim_and_process(task.id, fake_provider)
    query = await _first_chunk_content(version.id)

    async with TestSessionLocal() as db:
        await knowledge_service.archive_document(db, test_tenant["id"], document.id)
        results = await knowledge_retrieval_service.search(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            query=query,
            provider=fake_provider,
        )
        chunks = await db.scalar(
            select(func.count())
            .select_from(DocumentChunk)
            .where(DocumentChunk.version_id == version.id)
        )
    assert results == []
    assert chunks > 0
