"""知识库摄取 Worker。

独立于 API 与 Agent Run Worker 运行：

    python -m app.workers.knowledge_ingestion

职责：
1. 领取 knowledge_ingestion_tasks；
2. 读取原始文件并解析、切片；
3. 调用 Embedding Provider 生成向量；
4. 在一个事务里写入全部切片、完成版本并原子切换 active_version_id；
5. 失败时按次数退避重试，达到上限后把版本与任务标记失败。

关键不变量：
- 新版本完成前旧版本保持生效；
- 重复领取/崩溃重试会先删除该版本已有切片，绝不重复写入；
- 写回前校验 fencing_token，旧 Worker 无法覆盖新 Worker 的结果；
- Embedding 失败时版本绝不会被标记为 completed。
"""

import asyncio
import logging
import os
import socket
import uuid

from datetime import datetime, timezone

from dotenv import load_dotenv
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.db.session import AsyncSessionLocal, engine
from app.knowledge import embedding as embedding_module
from app.knowledge.chunking import chunk_document
from app.knowledge.parsing import DocumentParseError, UploadValidationError, parse_document
from app.knowledge.storage import StorageError, get_storage
from app.models.knowledge import (
    Document,
    DocumentChunk,
    DocumentStatus,
    DocumentVersion,
    DocumentVersionStatus,
    IngestionTaskStatus,
    KnowledgeIngestionTask,
)
from app.observability import setup_worker_observability, shutdown_observability
from app.observability.health import dependency_probe_loop, stop_metrics_server
from app.observability.heartbeat import HeartbeatLoop
from app.services import knowledge_ingestion_service
from app.workers.lifecycle import DrainOutcome, GracefulShutdown

logger = logging.getLogger(__name__)
POLL_INTERVAL = 1

# 每个 Worker 进程的稳定身份，用于租约归属与排障。
LEASE_OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _safe_error(exc: Exception) -> str:
    """把异常折算为可展示的安全摘要，不写入堆栈、密钥或完整内容。"""

    if isinstance(exc, (DocumentParseError, UploadValidationError, StorageError)):
        # 这些异常本身就是面向用户的安全文案。
        return str(exc)[:500]
    return f"文档处理失败（{type(exc).__name__}），系统将按策略重试。"[:500]


def _is_permanent(exc: Exception) -> bool:
    """判断错误是否无法通过重试自愈。

    文件格式错误、维度不匹配、Provider 配置错误重试多少次都不会成功，
    直接标记失败，避免无效重试与重复计费；网络/限流类错误才重试。
    """

    return isinstance(
        exc,
        (
            DocumentParseError,
            UploadValidationError,
            StorageError,
            embedding_module.EmbeddingConfigurationError,
            embedding_module.EmbeddingPermanentError,
            embedding_module.EmbeddingResponseError,
        ),
    )


def _build_chunk_row(
    *,
    tenant_id,
    document_id: uuid.UUID,
    version_id: uuid.UUID,
    draft,
    vector: list[float],
    model: str,
    dimension: int,
) -> DocumentChunk:
    """构造切片 ORM 行；元数据只保存不会敏感的来源信息。"""

    return DocumentChunk(
        tenant_id=tenant_id,
        document_id=document_id,
        version_id=version_id,
        chunk_index=draft.chunk_index,
        content=draft.content,
        content_hash=draft.content_hash,
        chunk_metadata={
            "section_title": draft.section_title,
            "page_number": draft.page_number,
            "source": "ingestion",
        },
        page_number=draft.page_number,
        section_title=draft.section_title,
        start_offset=draft.start_offset,
        end_offset=draft.end_offset,
        embedding=vector,
        embedding_model=model,
        embedding_dimension=dimension,
    )


async def _load_context(
    task_id: uuid.UUID,
) -> tuple[KnowledgeIngestionTask, Document, DocumentVersion] | None:
    """读取任务关联的文档与版本，并校验三者属于同一租户。"""

    async with AsyncSessionLocal() as db:
        task = await db.get(KnowledgeIngestionTask, task_id)
        if task is None:
            return None
        document = await db.get(Document, task.document_id)
        version = await db.get(DocumentVersion, task.version_id)
        if document is None or version is None:
            return None
        if (
            document.tenant_id != task.tenant_id
            or version.tenant_id != task.tenant_id
            or version.document_id != task.document_id
        ):
            logger.error("摄取任务 %s 的租户/文档关联不一致。", task.id)
            return None
        return task, document, version


async def _write_chunks_and_switch(
    *,
    task: KnowledgeIngestionTask,
    fencing_token: int,
    drafts,
    vectors: list[list[float]],
    model: str,
    dimension: int,
) -> bool:
    """单事务写入切片并原子切换版本。

    锁顺序固定为 文档 → 版本 → 任务，与 retry_version 保持一致，降低死锁概率。
    """

    async with AsyncSessionLocal.begin() as db:
        # 1. 锁文档：切换 active_version_id 必须与其他写入串行。
        document = await db.scalar(
            select(Document)
            .where(
                Document.id == task.document_id,
                Document.tenant_id == task.tenant_id,
            )
            .with_for_update()
        )
        if document is None:
            return False

        # 2. 锁版本并确认它仍属于本次任务。
        version = await db.scalar(
            select(DocumentVersion)
            .where(
                DocumentVersion.id == task.version_id,
                DocumentVersion.tenant_id == task.tenant_id,
            )
            .with_for_update()
        )
        if version is None:
            return False

        # 3. 锁任务并校验 fencing_token：租约失效时放弃写回。
        locked_task = await db.scalar(
            select(KnowledgeIngestionTask)
            .where(KnowledgeIngestionTask.id == task.id)
            .with_for_update()
        )
        now = datetime.now(timezone.utc)

        # 4. 归档优先：归档事务与本事务都先锁文档行，因此两者只能串行执行。
        #    文档已归档时绝不写入切片、绝不切换 active_version_id、绝不把状态
        #    改回 active；并把本 Worker 仍持有的任务落为 cancelled、释放租约。
        if document.status == DocumentStatus.ARCHIVED:
            if (
                locked_task is not None
                and locked_task.status == IngestionTaskStatus.PROCESSING
                and locked_task.fencing_token == fencing_token
            ):
                locked_task.status = IngestionTaskStatus.CANCELLED
                locked_task.lease_owner = None
                locked_task.lease_expires_at = None
                locked_task.last_error = "文档已归档，摄取结果放弃写入。"
                locked_task.updated_at = now
            logger.info(
                "文档 %s 已归档，放弃写入版本 %s。", document.id, version.id
            )
            return False

        if (
            locked_task is None
            or locked_task.status != IngestionTaskStatus.PROCESSING
            or locked_task.fencing_token != fencing_token
        ):
            logger.warning("摄取任务 %s 的租约已失效，放弃写回。", task.id)
            return False

        # 5. 幂等：先清理该版本可能存在的半成品切片，再整体写入。
        await db.execute(
            delete(DocumentChunk).where(
                DocumentChunk.tenant_id == task.tenant_id,
                DocumentChunk.version_id == version.id,
            )
        )
        db.add_all(
            [
                _build_chunk_row(
                    tenant_id=task.tenant_id,
                    document_id=task.document_id,
                    version_id=version.id,
                    draft=draft,
                    vector=vector,
                    model=model,
                    dimension=dimension,
                )
                for draft, vector in zip(drafts, vectors, strict=True)
            ]
        )
        await db.flush()

        # 6. 旧版本保留数据，只标记 superseded；随后原子切换文档生效版本。
        if (
            document.active_version_id is not None
            and document.active_version_id != version.id
        ):
            await db.execute(
                # 只更新仍处于 completed 的旧版本，重复切换不会破坏状态。
                update(DocumentVersion)
                .where(
                    DocumentVersion.id == document.active_version_id,
                    DocumentVersion.tenant_id == task.tenant_id,
                    DocumentVersion.status == DocumentVersionStatus.COMPLETED,
                )
                .values(status=DocumentVersionStatus.SUPERSEDED)
            )

        version.status = DocumentVersionStatus.COMPLETED
        version.chunk_count = len(drafts)
        version.embedding_model = model
        version.embedding_dimension = dimension
        version.error_message = None
        version.processed_at = now

        document.active_version_id = version.id
        document.status = DocumentStatus.ACTIVE
        document.storage_key = version.storage_key
        document.updated_at = now

        locked_task.status = IngestionTaskStatus.COMPLETED
        locked_task.lease_owner = None
        locked_task.lease_expires_at = None
        locked_task.last_error = None
        locked_task.updated_at = now
    return True


async def process_task(task: KnowledgeIngestionTask, provider) -> None:
    """处理一条已领取的任务；任何异常都转为任务失败/重试，不吞掉状态。"""

    fencing_token = task.fencing_token
    context = await _load_context(task.id)
    if context is None:
        async with AsyncSessionLocal.begin() as db:
            await knowledge_ingestion_service.fail_task(
                db,
                task,
                fencing_token=fencing_token,
                error="任务关联的文档或版本不存在。",
                retry_delay_seconds=settings.KNOWLEDGE_INGESTION_RETRY_DELAY_SECONDS,
                permanent=True,
            )
        return

    _, document, version = context

    # 处理前先确认文档没有被归档：归档后无需再花 Embedding 费用，
    # 直接把本版本仍未完成的任务取消（幂等，重复取消无副作用）。
    if document.status == DocumentStatus.ARCHIVED:
        async with AsyncSessionLocal.begin() as db:
            await knowledge_ingestion_service.cancel_tasks_for_version(
                db, task.tenant_id, version.id
            )
        logger.info("文档 %s 已归档，跳过任务 %s。", document.id, task.id)
        return

    try:
        storage = get_storage()
        data = await storage.read_bytes(version.storage_key)
        parsed = parse_document(data, document.filename, document.mime_type)
        drafts = chunk_document(
            parsed,
            chunk_size=settings.KNOWLEDGE_CHUNK_SIZE,
            chunk_overlap=settings.KNOWLEDGE_CHUNK_OVERLAP,
        )
        if not drafts:
            raise DocumentParseError("文档没有可索引的文本内容。")

        vectors = await provider.embed_documents([draft.content for draft in drafts])
        if len(vectors) != len(drafts):
            raise embedding_module.EmbeddingResponseError(
                "Embedding 返回数量与切片数量不一致。"
            )
        for vector in vectors:
            if len(vector) != settings.ARK_EMBEDDING_DIMENSION:
                raise embedding_module.EmbeddingResponseError(
                    "Embedding 维度与当前索引空间不一致。"
                )

        written = await _write_chunks_and_switch(
            task=task,
            fencing_token=fencing_token,
            drafts=drafts,
            vectors=vectors,
            model=settings.ARK_EMBEDDING_MODEL,
            dimension=settings.ARK_EMBEDDING_DIMENSION,
        )
        if written:
            logger.info(
                "文档 %s 版本 %s 摄取完成，共 %s 个切片。",
                document.id,
                version.version_number,
                len(drafts),
            )
    except Exception as exc:  # noqa: BLE001 - 统一记录并交给重试策略
        logger.exception("摄取任务 %s 处理失败。", task.id)
        summary = _safe_error(exc)
        async with AsyncSessionLocal.begin() as db:
            status = await knowledge_ingestion_service.fail_task(
                db,
                task,
                fencing_token=fencing_token,
                error=summary,
                retry_delay_seconds=settings.KNOWLEDGE_INGESTION_RETRY_DELAY_SECONDS,
                permanent=_is_permanent(exc),
            )
        if status == "failed":
            logger.error("摄取任务 %s 已达到最大尝试次数。", task.id)


async def _assert_index_dimension() -> None:
    """启动前校验数据库向量列维度与运行时配置一致。

    pgvector 的维度是建表时固化的结构（列类型 typmod），改 .env 不会改变它。
    如果两者不一致，宁可拒绝启动，也不要写入一批维度不符的向量后才在检索时
    才暴露问题。需要换维度时必须走「新迁移/重建索引空间」流程。
    """

    async with AsyncSessionLocal() as db:
        actual = await knowledge_ingestion_service.get_vector_column_dimension(db)
    if actual is None:
        raise RuntimeError(
            "无法读取 knowledge_document_chunks.embedding 的向量维度，"
            "请确认已执行 alembic upgrade head。"
        )
    if actual != settings.ARK_EMBEDDING_DIMENSION:
        raise RuntimeError(
            "Embedding 维度配置与数据库索引空间不一致："
            f"数据库 vector({actual})，当前 ARK_EMBEDDING_DIMENSION="
            f"{settings.ARK_EMBEDDING_DIMENSION}。"
            "修改 .env 不会改变已建列的维度，请新建迁移或重建索引空间。"
        )


async def serve(shutdown: GracefulShutdown | None = None) -> None:
    """Worker 主循环：收尾耗尽任务 → 领取 → 处理。

    收到退出信号后停止领取新任务；当前摄取任务在宽限期内尽量完成，
    超时取消后交由租约过期与重试机制接管（切片写入是单事务，取消安全）。
    """

    shutdown = shutdown or GracefulShutdown()
    shutdown.install()
    # Provider 在启动时初始化：缺少 ARK 配置会立即显式失败。
    provider = embedding_module.get_embedding_provider()
    await _assert_index_dimension()
    # 观测接入：/healthz 基于心跳判定存活，/metrics 供 Prometheus 抓取。
    health, metrics_server = setup_worker_observability(engine)
    probe_task = asyncio.create_task(dependency_probe_loop(engine))
    heartbeat = HeartbeatLoop(health)
    await heartbeat.start()
    logger.info("Knowledge Ingestion Worker started (%s)", LEASE_OWNER)
    try:
        while not shutdown.requested:
            try:
                async with AsyncSessionLocal.begin() as db:
                    await knowledge_ingestion_service.fail_exhausted_tasks(db)
                    task = await knowledge_ingestion_service.claim_next_task(
                        db,
                        lease_owner=LEASE_OWNER,
                        lease_seconds=settings.KNOWLEDGE_INGESTION_LEASE_SECONDS,
                    )
                if task is not None:
                    logger.info(
                        "摄取任务 %s 已领取（第 %s 次）。", task.id, task.attempts
                    )
                    outcome, _ = await shutdown.drain(
                        process_task(task, provider)
                    )
                    if outcome == DrainOutcome.TIMEOUT:
                        # 摄取任务被取消：租约过期后其他 Worker 重新领取，
                        # 写入前会清理半成品切片，不会重复提交 Embedding 费用。
                        return
                    continue
            except SQLAlchemyError:
                logger.exception("Knowledge Ingestion Worker 数据库操作失败。")
            # 可中断空闲等待：信号到达时立即进入退出流程。
            await shutdown.wait(POLL_INTERVAL)
    finally:
        await heartbeat.stop()
        probe_task.cancel()
        try:
            await probe_task
        except asyncio.CancelledError:
            pass
        stop_metrics_server(metrics_server)
        close = getattr(provider, "aclose", None)
        if close is not None:
            await close()
        await engine.dispose()
        shutdown_observability()


if __name__ == "__main__":
    load_dotenv()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    engine.echo = False
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
