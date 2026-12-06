"""第一轮代码审查问题的回归测试（真实 PostgreSQL + pgvector）。

覆盖四类修复：

1. 归档与 Worker 的并发竞态：归档必须取消任务、清空租约，并且 Worker 不得
   在文档归档后写回切片或切换 active_version_id；
2. RBAC 最小权限：迁移的授权 SQL 只把 knowledge:read 给读工单角色，
   knowledge:manage 只给具备管理职责（ticket:delete）的角色；
3. 关联完整性：「文档-版本-切片/任务」三元组外键阻止跨文档错挂；
4. Embedding 维度：数据库向量列维度必须与运行时配置一致。

Embedding 使用确定性的 Fake Provider，只验证事务与约束行为；真实 Ark 的
Smoke Test 与真实检索评估在已有测试/脚本中单独执行。
"""

import importlib.util
import uuid
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.knowledge.chunking import chunk_document
from app.knowledge.embedding import FakeEmbeddingProvider
from app.knowledge.parsing import parse_document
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
from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.tenant import Tenant
from app.services import (
    knowledge_ingestion_service,
    knowledge_retrieval_service,
    knowledge_service,
)
from app.workers import knowledge_ingestion as worker
from tests.fixtures.database import TestSessionLocal

POLICY_TEXT = (
    "退款政策\n\n"
    "商品签收后 7 天内，商品完好且不影响二次销售的，可以申请无理由退货。\n"
    "退款将在审核通过后 3 个工作日内原路退回。\n"
)

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "f6a1c8d4e2b7_add_knowledge_rag.py"
)


def _load_migration_module():
    """按文件路径加载迁移模块，避免依赖 migrations 是否为包。

    只取其中的授权 SQL 常量，在测试库上执行，断言迁移真实授予了哪些权限。
    """

    spec = importlib.util.spec_from_file_location(
        "knowledge_rag_migration_under_test", MIGRATION_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _provider() -> FakeEmbeddingProvider:
    return FakeEmbeddingProvider(dimension=settings.ARK_EMBEDDING_DIMENSION)


@pytest.fixture
def storage(tmp_path):
    return LocalFileStorage(tmp_path / "knowledge")


@pytest.fixture(autouse=True)
def worker_env(monkeypatch, storage):
    """让 Worker 与检索使用测试库、临时存储和确定性 Provider。"""

    monkeypatch.setattr(worker, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(worker, "get_storage", lambda: storage)
    monkeypatch.setattr(
        knowledge_retrieval_service.embedding_module,
        "get_embedding_provider",
        _provider,
    )


async def _upload(
    tenant_id,
    user_id,
    storage,
    *,
    title: str = "售后政策",
    content: str = POLICY_TEXT,
) -> tuple[Document, DocumentVersion, KnowledgeIngestionTask]:
    """创建一份待处理文档，返回文档、版本与排队中的任务。"""

    async with TestSessionLocal() as db:
        document, version = await knowledge_service.upload_new_document(
            db,
            storage,
            tenant_id=tenant_id,
            user_id=user_id,
            title=title,
            filename=f"{title}.txt",
            mime_type="text/plain",
            data=content.encode("utf-8"),
            category="policy",
            description="归档竞态测试",
        )
        task = await db.scalar(
            select(KnowledgeIngestionTask).where(
                KnowledgeIngestionTask.version_id == version.id
            )
        )
        assert task is not None
        return document, version, task


async def _claim(task_id) -> KnowledgeIngestionTask:
    """模拟 Worker 领取任务（fencing_token +1、持有租约）。"""

    async with TestSessionLocal.begin() as db:
        task = await knowledge_ingestion_service.claim_next_task(
            db, lease_owner="pytest-fix-worker", lease_seconds=60
        )
        assert task is not None
        assert task.id == task_id
    return task


async def _archive(tenant_id, document_id) -> Document:
    async with TestSessionLocal() as db:
        document = await knowledge_service.archive_document(
            db, tenant_id, document_id
        )
        assert document is not None
        return document


async def _chunk_count(version_id) -> int:
    async with TestSessionLocal() as db:
        return int(
            await db.scalar(
                select(func.count())
                .select_from(DocumentChunk)
                .where(DocumentChunk.version_id == version_id)
            )
            or 0
        )


async def _first_chunk_content(version_id) -> str:
    async with TestSessionLocal() as db:
        content = await db.scalar(
            select(DocumentChunk.content)
            .where(DocumentChunk.version_id == version_id)
            .order_by(DocumentChunk.chunk_index)
            .limit(1)
        )
    assert content
    return content


async def _drafts_and_vectors(storage, document, version, provider):
    """复现 Worker 的解析/切片/向量化阶段，用于直接调用写回函数。"""

    data = await storage.read_bytes(version.storage_key)
    parsed = parse_document(data, document.filename, document.mime_type)
    drafts = chunk_document(
        parsed,
        chunk_size=settings.KNOWLEDGE_CHUNK_SIZE,
        chunk_overlap=settings.KNOWLEDGE_CHUNK_OVERLAP,
    )
    vectors = await provider.embed_documents([draft.content for draft in drafts])
    return drafts, vectors


# ---------------------------------------------------------------------------
# 一、归档与 Worker 并发竞态
# ---------------------------------------------------------------------------


async def test_archive_cancels_pending_task_and_clears_lease(
    test_tenant, test_agent, storage
):
    """归档必须取消未完成任务、释放租约，并保留 fencing_token 不变。"""

    document, version, task = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )
    claimed = await _claim(task.id)
    assert claimed.status == IngestionTaskStatus.PROCESSING
    assert claimed.lease_expires_at is not None

    await _archive(test_tenant["id"], document.id)

    async with TestSessionLocal() as db:
        document = await db.get(Document, document.id)
        task = await db.get(KnowledgeIngestionTask, task.id)

    assert document.status == DocumentStatus.ARCHIVED
    assert task.status == IngestionTaskStatus.CANCELLED
    assert task.lease_owner is None
    assert task.lease_expires_at is None
    # 取消不重置令牌：旧 Worker 仍持原令牌，但状态已不是 processing。
    assert task.fencing_token == claimed.fencing_token


async def test_archived_document_task_is_never_claimed_again(
    test_tenant, test_agent, storage
):
    """归档后的任务不会再被领取，避免已归档文档被重新处理。"""

    document, version, task = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )
    await _claim(task.id)
    await _archive(test_tenant["id"], document.id)

    async with TestSessionLocal.begin() as db:
        claimed = await knowledge_ingestion_service.claim_next_task(
            db, lease_owner="pytest-fix-worker-2", lease_seconds=60
        )
    assert claimed is None


async def test_archive_before_worker_write_discards_all_output(
    test_tenant, test_agent, storage
):
    """归档先提交、Worker 后写回：禁止写切片、禁止切换生效版本。"""

    provider = _provider()
    document, version, task = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )
    claimed = await _claim(task.id)

    # 模拟 Worker 已完成解析与向量化，但还没进入写回事务。
    drafts, vectors = await _drafts_and_vectors(
        storage, document, version, provider
    )

    await _archive(test_tenant["id"], document.id)

    written = await worker._write_chunks_and_switch(
        task=claimed,
        fencing_token=claimed.fencing_token,
        drafts=drafts,
        vectors=vectors,
        model=settings.ARK_EMBEDDING_MODEL,
        dimension=settings.ARK_EMBEDDING_DIMENSION,
    )
    assert written is False

    async with TestSessionLocal() as db:
        document = await db.get(Document, document.id)
        version = await db.get(DocumentVersion, version.id)
        task = await db.get(KnowledgeIngestionTask, task.id)

    assert document.status == DocumentStatus.ARCHIVED
    assert document.active_version_id is None
    assert version.status != DocumentVersionStatus.COMPLETED
    assert task.status == IngestionTaskStatus.CANCELLED
    assert await _chunk_count(version.id) == 0


async def test_worker_completes_first_then_archive_stays_archived(
    test_tenant, test_agent, storage
):
    """Worker 先完成、归档后执行：文档归档且保留 active_version 供追溯。"""

    provider = _provider()
    document, version, task = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )
    claimed = await _claim(task.id)
    await worker.process_task(claimed, provider)

    async with TestSessionLocal() as db:
        document = await db.get(Document, document.id)
    assert document.status == DocumentStatus.ACTIVE
    assert document.active_version_id == version.id

    await _archive(test_tenant["id"], document.id)

    async with TestSessionLocal() as db:
        document = await db.get(Document, document.id)
        task = await db.get(KnowledgeIngestionTask, task.id)

    assert document.status == DocumentStatus.ARCHIVED
    # 归档不破坏历史：生效版本与切片仍保留，但检索会排除。
    assert document.active_version_id == version.id
    assert task.status == IngestionTaskStatus.COMPLETED
    assert await _chunk_count(version.id) > 0


async def test_archived_document_disappears_from_retrieval(
    test_tenant, test_agent, storage
):
    """归档后同一查询不再命中该文档，仍可在归档前命中。"""

    provider = _provider()
    document, version, task = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )
    claimed = await _claim(task.id)
    await worker.process_task(claimed, provider)
    query = await _first_chunk_content(version.id)

    async with TestSessionLocal() as db:
        before = await knowledge_retrieval_service.search(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            query=query,
            provider=provider,
        )
    assert before, "归档前应能检索到该文档"

    await _archive(test_tenant["id"], document.id)

    async with TestSessionLocal() as db:
        after = await knowledge_retrieval_service.search(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            query=query,
            provider=provider,
        )
    assert after == []


async def test_retry_rejected_for_archived_document(
    test_tenant, test_agent, storage
):
    """已归档文档不允许重试，否则任务会被重新激活。"""

    document, version, task = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )
    await _archive(test_tenant["id"], document.id)

    with pytest.raises(knowledge_service.KnowledgeConflict):
        async with TestSessionLocal() as db:
            await knowledge_service.retry_version(
                db, test_tenant["id"], document.id, version.id
            )


# ---------------------------------------------------------------------------
# 二、RBAC 最小权限
# ---------------------------------------------------------------------------


async def _create_role_with_permissions(db, tenant_id, code, permission_codes):
    """在指定租户下创建角色，并只授予给定的权限。"""

    role = Role(tenant_id=tenant_id, name=code, code=code)
    db.add(role)
    await db.flush()
    for permission_code in permission_codes:
        permission = await db.scalar(
            select(Permission).where(Permission.code == permission_code)
        )
        if permission is None:
            permission = Permission(name=permission_code, code=permission_code)
            db.add(permission)
            await db.flush()
        db.add(RolePermission(role_id=role.id, permission_id=permission.id))
    # 测试 Session 关闭了 autoflush，必须显式 flush 才能让后续 SQL 看到授权。
    await db.flush()
    return role


async def _role_permission_codes(db, role_id) -> set[str]:
    rows = await db.execute(
        select(Permission.code)
        .join(RolePermission, RolePermission.permission_id == Permission.id)
        .where(RolePermission.role_id == role_id)
    )
    return set(rows.scalars().all())


async def test_migration_grants_read_to_readers_and_manage_to_managers():
    """迁移授权 SQL：普通读工单角色只得到 read，管理角色才得到 manage。"""

    migration = _load_migration_module()

    async with TestSessionLocal() as db:
        tenant = Tenant(
            name="RBAC 修复测试", code=f"rbac-{uuid.uuid4().hex[:8]}"
        )
        db.add(tenant)
        await db.flush()
        reader = await _create_role_with_permissions(
            db, tenant.id, "reader", ["ticket:read"]
        )
        manager = await _create_role_with_permissions(
            db, tenant.id, "manager", ["ticket:read", "ticket:delete"]
        )
        tenant_id = tenant.id
        # rollback 会让 ORM 对象过期，先取出主键，避免清理阶段触发同步 IO。
        reader_id, manager_id = reader.id, manager.id
        try:
            await db.execute(text(migration.GRANT_READ_SQL))
            await db.execute(text(migration.GRANT_MANAGE_SQL))
            await db.commit()

            reader_codes = await _role_permission_codes(db, reader_id)
            manager_codes = await _role_permission_codes(db, manager_id)

            assert "knowledge:read" in reader_codes
            assert "knowledge:manage" not in reader_codes
            assert "knowledge:read" in manager_codes
            assert "knowledge:manage" in manager_codes
        finally:
            await db.rollback()
            await db.execute(
                delete(RolePermission).where(
                    RolePermission.role_id.in_([reader_id, manager_id])
                )
            )
            await db.execute(
                delete(Role).where(Role.id.in_([reader_id, manager_id]))
            )
            await db.execute(delete(Tenant).where(Tenant.id == tenant_id))
            await db.commit()


# ---------------------------------------------------------------------------
# 三、关联完整性（三元组外键）
# ---------------------------------------------------------------------------


async def test_chunk_cannot_reference_version_of_another_document(
    test_tenant, test_agent, storage
):
    """文档 B 的切片不能挂到文档 A 的版本上。"""

    doc_a, version_a, _ = await _upload(
        test_tenant["id"], test_agent["id"], storage, title="文档A"
    )
    doc_b, _, _ = await _upload(
        test_tenant["id"],
        test_agent["id"],
        storage,
        title="文档B",
        content=POLICY_TEXT + "补充条款。\n",
    )

    async with TestSessionLocal() as db:
        db.add(
            DocumentChunk(
                tenant_id=test_tenant["id"],
                document_id=doc_b.id,
                version_id=version_a.id,
                chunk_index=0,
                content="错挂切片",
                content_hash="0" * 64,
                chunk_metadata={},
                start_offset=0,
                end_offset=4,
                embedding=[0.0] * settings.ARK_EMBEDDING_DIMENSION,
                embedding_model=settings.ARK_EMBEDDING_MODEL,
                embedding_dimension=settings.ARK_EMBEDDING_DIMENSION,
            )
        )
        with pytest.raises(IntegrityError):
            await db.flush()
        await db.rollback()


async def test_task_cannot_reference_version_of_another_document(
    test_tenant, test_agent, storage
):
    """文档 B 的摄取任务不能挂到文档 A 的版本上。"""

    doc_a, version_a, _ = await _upload(
        test_tenant["id"], test_agent["id"], storage, title="任务文档A"
    )
    doc_b, _, _ = await _upload(
        test_tenant["id"],
        test_agent["id"],
        storage,
        title="任务文档B",
        content=POLICY_TEXT + "任务补充。\n",
    )

    async with TestSessionLocal() as db:
        # 直接插入一个没有任务的版本，避免撞上 (version_id) 唯一约束，
        # 从而确保本次失败一定来自三元组外键。
        second_version = DocumentVersion(
            tenant_id=test_tenant["id"],
            document_id=doc_a.id,
            version_number=2,
            file_hash="b" * 64,
            storage_key="unused",
            status=DocumentVersionStatus.PENDING,
        )
        db.add(second_version)
        await db.flush()

        db.add(
            KnowledgeIngestionTask(
                tenant_id=test_tenant["id"],
                document_id=doc_b.id,
                version_id=second_version.id,
                status=IngestionTaskStatus.PENDING,
                max_attempts=3,
            )
        )
        with pytest.raises(IntegrityError):
            await db.flush()
        await db.rollback()


async def test_active_version_must_belong_to_same_document(
    test_tenant, test_agent, storage
):
    """文档的 active_version_id 不能指向别的文档的版本。"""

    doc_a, _, _ = await _upload(
        test_tenant["id"], test_agent["id"], storage, title="生效文档A"
    )
    _, version_b, _ = await _upload(
        test_tenant["id"],
        test_agent["id"],
        storage,
        title="生效文档B",
        content=POLICY_TEXT + "生效补充。\n",
    )

    async with TestSessionLocal() as db:
        document = await db.get(Document, doc_a.id)
        document.active_version_id = version_b.id
        with pytest.raises(IntegrityError):
            # 约束是 DEFERRABLE INITIALLY DEFERRED，违规在提交时暴露。
            await db.commit()
        await db.rollback()


# ---------------------------------------------------------------------------
# 四、Embedding 维度与数据库结构一致性
# ---------------------------------------------------------------------------


async def test_vector_column_dimension_matches_runtime_settings():
    """数据库向量列维度必须与运行时配置一致。"""

    async with TestSessionLocal() as db:
        actual = await knowledge_ingestion_service.get_vector_column_dimension(db)
    assert actual == settings.ARK_EMBEDDING_DIMENSION


async def test_worker_refuses_to_start_on_dimension_mismatch(monkeypatch):
    """只改 .env 造成维度分叉时，Worker 启动校验必须显式失败。"""

    monkeypatch.setattr(
        settings, "ARK_EMBEDDING_DIMENSION", settings.ARK_EMBEDDING_DIMENSION + 1
    )
    with pytest.raises(RuntimeError):
        await worker._assert_index_dimension()
