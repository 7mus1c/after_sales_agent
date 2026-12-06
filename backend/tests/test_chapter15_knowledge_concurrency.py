"""第十五章：知识库锁顺序与真实并发回归测试。

本文件不使用「顺序调用」模拟并发，而是用多个独立 AsyncSession（独立数据库
连接）在同一事件循环里真正并发执行，验证统一锁顺序：

    knowledge_documents → knowledge_document_versions → knowledge_ingestion_tasks

覆盖场景：
1. 领取任务与归档并发；
2. 失败收敛与归档并发；
3. 最终写回与归档并发；
4. 多个 Worker 同时领取不同任务（且同一任务不会被重复领取）；
5. 归档与任务重试并发；
6. 归档持有文档锁时，领取必须靠 SKIP LOCKED 立即跳过而不是等待。

所有并发测试都设置超时，避免锁等待导致测试永久挂起。
"""

import asyncio

import pytest
from sqlalchemy import select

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

# 并发测试的统一超时：超过该时间视为锁等待/死锁，直接失败而不是挂起。
CONCURRENCY_TIMEOUT = 20


def _provider() -> FakeEmbeddingProvider:
    return FakeEmbeddingProvider(dimension=settings.ARK_EMBEDDING_DIMENSION)


@pytest.fixture
def storage(tmp_path):
    return LocalFileStorage(tmp_path / "knowledge")


@pytest.fixture(autouse=True)
def worker_env(monkeypatch, storage):
    """让 Worker 与检索使用测试库、临时存储与确定性 Provider。"""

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
    """创建一份待处理文档（每个文档一个任务）。"""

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
            description="并发测试",
        )
        task = await db.scalar(
            select(KnowledgeIngestionTask).where(
                KnowledgeIngestionTask.version_id == version.id
            )
        )
        assert task is not None
        return document, version, task


async def _claim_once(owner: str, lease_seconds: int = 60):
    """用独立连接执行一次领取，供并发场景调用。"""

    async with TestSessionLocal.begin() as db:
        return await knowledge_ingestion_service.claim_next_task(
            db, lease_owner=owner, lease_seconds=lease_seconds
        )


async def _archive_once(tenant_id, document_id) -> Document:
    async with TestSessionLocal() as db:
        document = await knowledge_service.archive_document(
            db, tenant_id, document_id
        )
        assert document is not None
        return document


async def _drafts_and_vectors(storage, document, version, provider):
    data = await storage.read_bytes(version.storage_key)
    parsed = parse_document(data, document.filename, document.mime_type)
    drafts = chunk_document(
        parsed,
        chunk_size=settings.KNOWLEDGE_CHUNK_SIZE,
        chunk_overlap=settings.KNOWLEDGE_CHUNK_OVERLAP,
    )
    vectors = await provider.embed_documents([draft.content for draft in drafts])
    return drafts, vectors


async def _reload(document_id, task_id, version_id):
    async with TestSessionLocal() as db:
        document = await db.get(Document, document_id)
        task = await db.get(KnowledgeIngestionTask, task_id)
        version = await db.get(DocumentVersion, version_id)
        chunk_count = len(
            list(
                await db.scalars(
                    select(DocumentChunk.id).where(
                        DocumentChunk.version_id == version_id
                    )
                )
            )
        )
        return document, task, version, chunk_count


async def test_claim_and_archive_concurrently(
    test_tenant, test_agent, storage
):
    """领取任务与归档并发：不允许死锁，归档后不得残留可执行任务。"""

    document, version, task = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )

    archived, claimed = await asyncio.wait_for(
        asyncio.gather(
            _archive_once(test_tenant["id"], document.id),
            _claim_once("concurrent-claim"),
        ),
        timeout=CONCURRENCY_TIMEOUT,
    )

    assert archived.status == DocumentStatus.ARCHIVED
    # 领取结果只能是「没领到」或「领到后又被归档取消」，不能停留在可执行状态。
    if claimed is not None:
        assert claimed.fencing_token >= 1

    document, task, version, _ = await _reload(document.id, task.id, version.id)
    assert document.status == DocumentStatus.ARCHIVED
    assert task.status not in (
        IngestionTaskStatus.PENDING,
        IngestionTaskStatus.PROCESSING,
    )
    assert task.lease_owner is None
    assert task.fencing_token >= 0


async def test_fail_task_and_archive_concurrently(
    test_tenant, test_agent, storage
):
    """失败收敛与归档并发：锁顺序一致，不产生反向等待或死锁。"""

    document, version, task = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )
    claimed = await _claim_once("concurrent-fail")

    async def fail_once():
        async with TestSessionLocal.begin() as db:
            return await knowledge_ingestion_service.fail_task(
                db,
                claimed,
                fencing_token=claimed.fencing_token,
                error="模拟一次可恢复失败",
                retry_delay_seconds=0,
            )

    await asyncio.wait_for(
        asyncio.gather(
            _archive_once(test_tenant["id"], document.id),
            fail_once(),
        ),
        timeout=CONCURRENCY_TIMEOUT,
    )

    document, task, version, _ = await _reload(document.id, task.id, version.id)
    assert document.status == DocumentStatus.ARCHIVED
    # 归档会取消所有待执行任务，因此最终不可能是 pending/processing。
    assert task.status == IngestionTaskStatus.CANCELLED
    assert task.lease_owner is None
    assert version.status != DocumentVersionStatus.COMPLETED
    assert document.active_version_id is None


async def test_writeback_and_archive_concurrently(
    test_tenant, test_agent, storage
):
    """最终写回与归档并发：结果由行锁唯一确定，归档后不会复活。"""

    provider = _provider()
    document, version, task = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )
    claimed = await _claim_once("concurrent-write")
    drafts, vectors = await _drafts_and_vectors(
        storage, document, version, provider
    )

    async def write_once():
        return await worker._write_chunks_and_switch(
            task=claimed,
            fencing_token=claimed.fencing_token,
            drafts=drafts,
            vectors=vectors,
            model=settings.ARK_EMBEDDING_MODEL,
            dimension=settings.ARK_EMBEDDING_DIMENSION,
        )

    written, archived = await asyncio.wait_for(
        asyncio.gather(
            write_once(),
            _archive_once(test_tenant["id"], document.id),
        ),
        timeout=CONCURRENCY_TIMEOUT,
    )

    document, task, version, chunk_count = await _reload(
        document.id, task.id, version.id
    )
    assert archived.status == DocumentStatus.ARCHIVED
    assert document.status == DocumentStatus.ARCHIVED
    # 写回成功时版本已完成、切片保留供追溯；失败时不产生任何切片。
    if written:
        assert version.status == DocumentVersionStatus.COMPLETED
        assert chunk_count > 0
        assert document.active_version_id == version.id
    else:
        assert version.status != DocumentVersionStatus.COMPLETED
        assert chunk_count == 0
        assert document.active_version_id is None

    # 无论谁先提交，归档文档都不能再出现在检索结果里。
    async with TestSessionLocal() as db:
        results = await knowledge_retrieval_service.search(
            db,
            tenant_id=test_tenant["id"],
            user_id=test_agent["id"],
            query="退款 7 天",
            provider=provider,
        )
    assert results == []


async def test_multiple_workers_claim_different_tasks(
    test_tenant, test_agent, storage
):
    """多个 Worker 并发领取不同任务：都成功且互不重复。"""

    _document_a, _version_a, task_a = await _upload(
        test_tenant["id"], test_agent["id"], storage, title="并发文档A"
    )
    _document_b, _version_b, task_b = await _upload(
        test_tenant["id"],
        test_agent["id"],
        storage,
        title="并发文档B",
        content=POLICY_TEXT + "补充：换货需保持包装完整。\n",
    )

    first, second = await asyncio.wait_for(
        asyncio.gather(_claim_once("worker-a"), _claim_once("worker-b")),
        timeout=CONCURRENCY_TIMEOUT,
    )
    assert first is not None and second is not None
    assert {first.id, second.id} == {task_a.id, task_b.id}

    # 再并发领取一次：没有剩余可领取任务。
    third, fourth = await asyncio.wait_for(
        asyncio.gather(_claim_once("worker-c"), _claim_once("worker-d")),
        timeout=CONCURRENCY_TIMEOUT,
    )
    assert third is None and fourth is None

    async with TestSessionLocal() as db:
        tasks = list(
            await db.scalars(
                select(KnowledgeIngestionTask).where(
                    KnowledgeIngestionTask.id.in_([task_a.id, task_b.id])
                )
            )
        )
    assert all(task.status == IngestionTaskStatus.PROCESSING for task in tasks)
    assert all(task.fencing_token == 1 for task in tasks)
    assert {task.lease_owner for task in tasks} == {"worker-a", "worker-b"}


async def test_same_task_is_claimed_only_once_concurrently(
    test_tenant, test_agent, storage
):
    """同一任务被两个 Worker 并发领取时，只能有一个成功。"""

    _, _, task = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )

    results = await asyncio.wait_for(
        asyncio.gather(_claim_once("worker-x"), _claim_once("worker-y")),
        timeout=CONCURRENCY_TIMEOUT,
    )
    claimed = [item for item in results if item is not None]
    assert len(claimed) == 1
    assert claimed[0].id == task.id
    assert claimed[0].fencing_token == 1


async def test_retry_and_archive_concurrently(
    test_tenant, test_agent, storage
):
    """归档与任务重试并发：重试要么被拒绝，要么随后被归档取消。"""

    document, version, task = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )
    claimed = await _claim_once("concurrent-retry")

    # 先把版本推进到 failed，让 retry_version 具备业务前提。
    async with TestSessionLocal.begin() as db:
        status = await knowledge_ingestion_service.fail_task(
            db,
            claimed,
            fencing_token=claimed.fencing_token,
            error="构造失败版本",
            retry_delay_seconds=0,
            permanent=True,
        )
    assert status == "failed"

    async def retry_once():
        async with TestSessionLocal() as db:
            try:
                await knowledge_service.retry_version(
                    db, test_tenant["id"], document.id, version.id
                )
                return "retried"
            except knowledge_service.KnowledgeConflict:
                return "rejected"

    outcome, archived = await asyncio.wait_for(
        asyncio.gather(
            retry_once(),
            _archive_once(test_tenant["id"], document.id),
        ),
        timeout=CONCURRENCY_TIMEOUT,
    )
    assert outcome in {"retried", "rejected"}
    assert archived.status == DocumentStatus.ARCHIVED

    document, task, version, chunk_count = await _reload(
        document.id, task.id, version.id
    )
    assert document.status == DocumentStatus.ARCHIVED
    if outcome == "retried":
        # 重试先提交 → 归档随后必须把重新排队的任务取消。
        assert task.status == IngestionTaskStatus.CANCELLED
        assert task.lease_owner is None
    else:
        # 归档先提交 → 重试被拒绝，任务停留在 failed（归档只取消待执行任务）。
        assert task.status == IngestionTaskStatus.FAILED
    # 两种交错都不得留下仍可执行的任务。
    assert task.status not in (
        IngestionTaskStatus.PENDING,
        IngestionTaskStatus.PROCESSING,
    )
    assert version.status != DocumentVersionStatus.COMPLETED
    assert chunk_count == 0
    assert document.active_version_id is None


async def test_claim_skips_locked_document_without_waiting(
    test_tenant, test_agent, storage
):
    """归档持有文档锁时，领取必须立即跳过（SKIP LOCKED），不能阻塞等待。"""

    document, _, _ = await _upload(
        test_tenant["id"], test_agent["id"], storage
    )

    async with TestSessionLocal() as archive_db:
        # 模拟归档事务的第一步：持文档行锁但尚未提交。
        await archive_db.scalar(
            select(Document)
            .where(Document.id == document.id)
            .with_for_update()
        )
        loop = asyncio.get_running_loop()
        started = loop.time()
        claimed = await asyncio.wait_for(
            _claim_once("blocked-worker"), timeout=5
        )
        elapsed = loop.time() - started
        await archive_db.rollback()

    assert claimed is None
    # 若发生锁等待，这里的耗时会接近 5 秒并触发超时；SKIP LOCKED 应当立即返回。
    assert elapsed < 3
