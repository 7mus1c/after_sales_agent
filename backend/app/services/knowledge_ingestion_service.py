"""文档摄取任务的状态机、并发控制与统一锁顺序。

任务生命周期：

    pending ──领取──▶ processing ──完成──▶ completed
       ▲                  │
       └──失败但未达上限──┤
                          └──达到上限（或被归档取消）──▶ failed / cancelled

并发保护：
- 领取使用 SELECT ... FOR UPDATE SKIP LOCKED，多个 Worker 不会拿到同一条任务；
- 每次领取递增 fencing_token，旧 Worker 即使恢复执行也无法写回；
- lease_expires_at 过期后任务可以被重新领取，覆盖 Worker 崩溃场景。

统一锁顺序（所有多行写事务都必须遵守）：

    knowledge_documents → knowledge_document_versions → knowledge_ingestion_tasks

原因：归档要锁文档并取消任务，Worker 写回要锁文档再切换版本，失败收敛要改
版本与文档状态。如果允许「先锁任务、再锁文档」的反向路径，两个事务就可能互相
等待形成 PostgreSQL deadlock。因此领取任务也改成「先选出候选（只读）→ 按上述
顺序加锁并重新校验」。候选查询不带锁，锁冲突时用 SKIP LOCKED 跳过而不是等待，
这样多个 Worker 仍可并行领取不同任务，且不会与归档形成反向锁等待。
"""

import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.knowledge import (
    Document,
    DocumentStatus,
    DocumentVersion,
    DocumentVersionStatus,
    IngestionTaskStatus,
    KnowledgeIngestionTask,
)

# 错误摘要长度上限：既保留排障线索，也避免把超长堆栈写进数据库。
ERROR_MAX_LENGTH = 500

# 每轮领取/收尾最多检查的候选任务数。候选只读、不加锁，真正的串行化发生在
# 下面的「文档 → 版本 → 任务」加锁环节，因此上限只影响单轮吞吐，不影响正确性。
CLAIM_CANDIDATE_LIMIT = 20
EXHAUSTED_CANDIDATE_LIMIT = 50


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _safe_error(error: str) -> str:
    """裁剪错误摘要，去掉可能的多行堆栈。"""

    first_line = (error or "文档处理失败。").strip().splitlines()[0]
    return first_line[:ERROR_MAX_LENGTH]


async def _lock_document(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    *,
    skip_locked: bool = False,
) -> Document | None:
    """统一锁顺序第 1 步：锁定文档行。

    skip_locked=True 用于领取任务：文档正被归档/写回持有时直接跳过该候选，
    既不阻塞 Worker，也不会产生「任务锁等文档锁」的反向等待。
    """

    statement = select(Document).where(
        Document.tenant_id == tenant_id, Document.id == document_id
    )
    statement = (
        statement.with_for_update(skip_locked=True)
        if skip_locked
        else statement.with_for_update()
    )
    return await db.scalar(statement)


async def _lock_version(
    db: AsyncSession, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> DocumentVersion | None:
    """统一锁顺序第 2 步：锁定版本行。"""

    return await db.scalar(
        select(DocumentVersion)
        .where(
            DocumentVersion.tenant_id == tenant_id,
            DocumentVersion.id == version_id,
        )
        .with_for_update()
    )


async def _lock_versions_for_document(
    db: AsyncSession, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> list[DocumentVersion]:
    """按 id 升序锁定文档的全部版本，固定多行加锁顺序。"""

    return list(
        await db.scalars(
            select(DocumentVersion)
            .where(
                DocumentVersion.tenant_id == tenant_id,
                DocumentVersion.document_id == document_id,
            )
            .order_by(DocumentVersion.id)
            .with_for_update()
        )
    )


async def _lock_pending_tasks(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
) -> list[KnowledgeIngestionTask]:
    """统一锁顺序第 3 步：按 id 升序锁定待取消/待收敛的任务。"""

    conditions = [
        KnowledgeIngestionTask.tenant_id == tenant_id,
        KnowledgeIngestionTask.status.in_(
            [IngestionTaskStatus.PENDING, IngestionTaskStatus.PROCESSING]
        ),
    ]
    if document_id is not None:
        conditions.append(KnowledgeIngestionTask.document_id == document_id)
    if version_id is not None:
        conditions.append(KnowledgeIngestionTask.version_id == version_id)
    return list(
        await db.scalars(
            select(KnowledgeIngestionTask)
            .where(*conditions)
            .order_by(KnowledgeIngestionTask.id)
            .with_for_update()
        )
    )


def _cancel_task(task: KnowledgeIngestionTask, *, reason: str) -> None:
    """把任务收敛为 cancelled 并释放租约；不触碰 fencing_token。"""

    task.status = IngestionTaskStatus.CANCELLED
    task.lease_owner = None
    task.lease_expires_at = None
    task.last_error = reason
    task.updated_at = _now()


async def claim_next_task(
    db: AsyncSession, *, lease_owner: str, lease_seconds: int
) -> KnowledgeIngestionTask | None:
    """领取一条可执行任务：普通待处理或租约已过期的处理中任务。

    旧的实现用一条 `UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP LOCKED)`
    同时完成「选任务 + 锁任务」，锁顺序是 任务 → 版本 → 文档，与归档/写回的
    文档优先顺序相反，存在真实死锁可能。现在改成两阶段：

    1. 只读地选出若干候选任务（不加任何锁）；
    2. 按 文档 → 版本 → 任务 的顺序逐个尝试加锁，并在最终写入前重新校验
       状态、租约、attempts 与文档是否已归档。

    文档/任务锁使用 SKIP LOCKED：被归档或写回占用的候选直接跳过，既不等待，
    也不阻塞其他 Worker 领取别的任务，从而保留多 Worker 并行与 SKIP LOCKED 语义。

    Identity Map 注意：候选阶段只读取标量字段（id/tenant/document/version），
    绝不提前把 Task ORM 对象放进 Session。否则后续 `SELECT ... FOR UPDATE`
    会直接返回 Identity Map 里的陈旧实例，导致「另一个事务已取消任务，本事务
    却按旧状态重新领取并把 processing 写回数据库」。最终的任务加锁查询统一带
    `populate_existing=True`，强制用数据库最新行刷新对象后再做判断。
    """

    now = func.statement_timestamp()
    # 候选只取标量字段：不构造 ORM 实体，避免提前污染 Identity Map。
    candidate_rows = (
        await db.execute(
            select(
                KnowledgeIngestionTask.id,
                KnowledgeIngestionTask.tenant_id,
                KnowledgeIngestionTask.document_id,
                KnowledgeIngestionTask.version_id,
            )
            .where(
                KnowledgeIngestionTask.attempts
                < KnowledgeIngestionTask.max_attempts,
                or_(
                    KnowledgeIngestionTask.status == IngestionTaskStatus.PENDING,
                    and_(
                        KnowledgeIngestionTask.status
                        == IngestionTaskStatus.PROCESSING,
                        KnowledgeIngestionTask.lease_expires_at.is_not(None),
                        KnowledgeIngestionTask.lease_expires_at <= now,
                    ),
                ),
            )
            .order_by(
                KnowledgeIngestionTask.next_attempt_at,
                KnowledgeIngestionTask.created_at,
                KnowledgeIngestionTask.id,
            )
            .limit(CLAIM_CANDIDATE_LIMIT)
        )
    ).all()
    if not candidate_rows:
        return None

    db_now = await db.scalar(select(now))
    if db_now is None:  # pragma: no cover - 数据库时间永远可读
        return None

    for candidate in candidate_rows:
        # 1. 锁文档（SKIP LOCKED）：被其他事务占用或已归档时跳过该候选。
        document = await _lock_document(
            db,
            candidate.tenant_id,
            candidate.document_id,
            skip_locked=True,
        )
        if document is None or document.status == DocumentStatus.ARCHIVED:
            continue

        # 2. 锁版本。
        version = await _lock_version(db, candidate.tenant_id, candidate.version_id)
        if version is None:
            continue

        # 3. 锁任务，并强制刷新为数据库最新状态后再复核。
        #    populate_existing=True 是这里的关键：即使 Session 里已有同 id 的
        #    Task 实例（例如同一 Session 之前读过），也必须用锁到的行覆盖它。
        task = await db.scalar(
            select(KnowledgeIngestionTask)
            .where(KnowledgeIngestionTask.id == candidate.id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if task is None:
            continue
        # 锁内重新校验全部可领取条件，不依赖候选阶段读到的任何状态。
        if task.attempts >= task.max_attempts:
            continue
        if task.next_attempt_at is None:  # pragma: no cover - 列非空
            continue
        if task.status == IngestionTaskStatus.PENDING:
            if task.next_attempt_at > db_now:
                continue
        elif task.status == IngestionTaskStatus.PROCESSING:
            # 只有租约确实过期的处理中任务才允许被重新领取。
            if task.lease_expires_at is None or task.lease_expires_at > db_now:
                continue
        else:
            continue

        # 领取成功：递增 fencing_token（单调递增），写入租约。
        task.status = IngestionTaskStatus.PROCESSING
        task.attempts += 1
        task.fencing_token += 1
        task.lease_owner = lease_owner
        task.lease_expires_at = db_now + timedelta(seconds=lease_seconds)
        task.updated_at = db_now

        # 版本进入 processing；已有生效版本的文档保持 active，旧版本仍可检索。
        if version.status in (
            DocumentVersionStatus.PENDING,
            DocumentVersionStatus.FAILED,
            DocumentVersionStatus.PROCESSING,
        ):
            version.status = DocumentVersionStatus.PROCESSING
            version.error_message = None
        if document.active_version_id is None and document.status != DocumentStatus.ARCHIVED:
            document.status = DocumentStatus.PROCESSING
            document.updated_at = db_now

        # 立即 flush：主循环随后提交事务，调用方拿到的对象已是领取后的状态。
        await db.flush()
        return task
    return None


async def fail_exhausted_tasks(db: AsyncSession) -> None:
    """把已经耗尽尝试次数、但仍留在队列里的任务收尾。

    Worker 在最后一次领取后崩溃时，任务会停在 processing；租约过期后
    claim 不会再领取它（attempts 已达上限），必须显式标记失败。

    这里同样遵守 文档 → 版本 → 任务 的锁顺序：先只读选出候选，再逐个加锁收敛。
    文档/任务锁使用 SKIP LOCKED，避免与正在写回或归档的事务互相等待。

    与 claim 一样，候选阶段只读标量字段，不提前 `db.get` 加载 Task 实体；
    最终加锁查询使用 `populate_existing=True`，确保按数据库最新状态（可能已被
    其他事务完成、取消或重新排队）决定是否收敛失败。
    """

    # 候选只取标量字段，避免把陈旧 Task 实例放进 Identity Map。
    candidate_rows = (
        await db.execute(
            select(
                KnowledgeIngestionTask.id,
                KnowledgeIngestionTask.tenant_id,
                KnowledgeIngestionTask.document_id,
                KnowledgeIngestionTask.version_id,
            )
            .where(
                KnowledgeIngestionTask.attempts
                >= KnowledgeIngestionTask.max_attempts,
                or_(
                    KnowledgeIngestionTask.status == IngestionTaskStatus.PENDING,
                    and_(
                        KnowledgeIngestionTask.status
                        == IngestionTaskStatus.PROCESSING,
                        KnowledgeIngestionTask.lease_expires_at.is_not(None),
                        KnowledgeIngestionTask.lease_expires_at
                        <= func.statement_timestamp(),
                    ),
                ),
            )
            .order_by(KnowledgeIngestionTask.id)
            .limit(EXHAUSTED_CANDIDATE_LIMIT)
        )
    ).all()
    if not candidate_rows:
        return

    db_now = await db.scalar(select(func.statement_timestamp()))
    if db_now is None:  # pragma: no cover - 数据库时间永远可读
        return

    for candidate in candidate_rows:
        document = await _lock_document(
            db,
            candidate.tenant_id,
            candidate.document_id,
            skip_locked=True,
        )
        if document is None or document.status == DocumentStatus.ARCHIVED:
            # 归档优先：已归档文档的任务已被取消，这里不再改写任何状态。
            continue

        version = await _lock_version(db, candidate.tenant_id, candidate.version_id)
        if version is None:
            continue

        # 强制刷新：候选阶段读到的 attempts/status 不能作为收敛依据。
        task = await db.scalar(
            select(KnowledgeIngestionTask)
            .where(KnowledgeIngestionTask.id == candidate.id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if task is None:
            continue
        if task.attempts < task.max_attempts:
            continue
        if task.status == IngestionTaskStatus.PROCESSING:
            # 锁内复核租约：仍被其他 Worker 有效持有时不抢占。
            if task.lease_expires_at is None or task.lease_expires_at > db_now:
                continue
        elif task.status != IngestionTaskStatus.PENDING:
            continue

        error = task.last_error or "处理尝试次数已耗尽。"
        task.status = IngestionTaskStatus.FAILED
        task.lease_owner = None
        task.lease_expires_at = None
        task.last_error = error
        task.updated_at = _now()
        _mark_version_failed(document, version, error)


def _mark_version_failed(
    document: Document, version: DocumentVersion, error: str
) -> None:
    """失败版本落地（调用方必须已按统一顺序持有文档与版本行锁）。

    版本标记失败；只有文档还没有任何生效版本时才把文档标记失败，
    已归档文档的状态不会被失败收敛覆盖。
    """

    version.status = DocumentVersionStatus.FAILED
    version.error_message = _safe_error(error)
    if document.active_version_id is None and document.status != DocumentStatus.ARCHIVED:
        document.status = DocumentStatus.FAILED
        document.updated_at = _now()


async def fail_task(
    db: AsyncSession,
    task: KnowledgeIngestionTask,
    *,
    fencing_token: int,
    error: str,
    retry_delay_seconds: int,
    permanent: bool = False,
) -> str | None:
    """记录一次失败尝试。

    permanent=True 用于维度不匹配、解析失败等无法自愈的错误，直接标记失败；
    其余错误在未达次数上限时重新排队。
    返回 "pending"（已重新排队）或 "failed"（达到上限/永久失败）；
    返回 None 表示租约/令牌已失效，调用方不得写回任何状态。

    锁顺序：文档 → 版本 → 任务。旧实现先锁任务再改版本/文档，会与 Worker
    写回、归档形成反向等待，这里按统一顺序重排后再做「状态 + 令牌」校验。
    """

    document = await _lock_document(db, task.tenant_id, task.document_id)
    if document is None:
        return None
    version = await _lock_version(db, task.tenant_id, task.version_id)
    if version is None:
        return None

    locked = await db.scalar(
        select(KnowledgeIngestionTask)
        .where(KnowledgeIngestionTask.id == task.id)
        .with_for_update()
    )
    if locked is None:
        return None
    if (
        locked.status != IngestionTaskStatus.PROCESSING
        or locked.fencing_token != fencing_token
    ):
        return None

    now = _now()
    locked.last_error = _safe_error(error)
    locked.lease_owner = None
    locked.lease_expires_at = None
    locked.updated_at = now

    if permanent or locked.attempts >= locked.max_attempts:
        locked.status = IngestionTaskStatus.FAILED
        _mark_version_failed(document, version, error)
        return "failed"

    locked.status = IngestionTaskStatus.PENDING
    locked.next_attempt_at = now + timedelta(seconds=retry_delay_seconds)
    # 版本回到 pending，清空上一轮错误摘要；任务保留 last_error 供排障。
    version.status = DocumentVersionStatus.PENDING
    version.error_message = None
    return "pending"


async def complete_task(
    db: AsyncSession, task: KnowledgeIngestionTask, *, fencing_token: int
) -> bool:
    """把任务标记完成；令牌不匹配时返回 False。"""

    updated = await db.scalar(
        update(KnowledgeIngestionTask)
        .where(
            KnowledgeIngestionTask.id == task.id,
            KnowledgeIngestionTask.status == IngestionTaskStatus.PROCESSING,
            KnowledgeIngestionTask.fencing_token == fencing_token,
        )
        .values(
            status=IngestionTaskStatus.COMPLETED,
            lease_owner=None,
            lease_expires_at=None,
            last_error=None,
            updated_at=func.clock_timestamp(),
        )
        .returning(KnowledgeIngestionTask.id)
    )
    return updated is not None


async def assert_fence(
    db: AsyncSession, task_id: uuid.UUID, fencing_token: int
) -> bool:
    """最终写回前再次确认任务仍由本次领取持有。"""

    row = await db.scalar(
        select(KnowledgeIngestionTask.id).where(
            KnowledgeIngestionTask.id == task_id,
            KnowledgeIngestionTask.status == IngestionTaskStatus.PROCESSING,
            KnowledgeIngestionTask.fencing_token == fencing_token,
        )
    )
    return row is not None


async def cancel_tasks_for_version(
    db: AsyncSession, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> int:
    """取消某个版本下未完成的任务（例如文档已归档、Worker 提前退出）。

    锁顺序：文档 → 版本 → 任务。版本与文档的归属关系不可变，因此先无锁读出
    document_id，再按统一顺序加锁；这样即使单独调用也不会引入反向锁等待。
    """

    document_id = await db.scalar(
        select(DocumentVersion.document_id).where(
            DocumentVersion.tenant_id == tenant_id,
            DocumentVersion.id == version_id,
        )
    )
    if document_id is None:
        return 0

    document = await _lock_document(db, tenant_id, document_id)
    if document is None:
        return 0
    if await _lock_version(db, tenant_id, version_id) is None:
        return 0

    tasks = await _lock_pending_tasks(
        db, tenant_id=tenant_id, version_id=version_id
    )
    for task in tasks:
        # 取消不重置 fencing_token：旧 Worker 仍持原令牌，但状态已不是 processing。
        _cancel_task(task, reason="文档已归档，摄取任务取消。")
    return len(tasks)


async def cancel_tasks_for_document(
    db: AsyncSession, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> int:
    """归档文档时取消该文档全部未完成任务，并释放租约。

    锁顺序：文档 → 版本（按 id 升序）→ 任务（按 id 升序）。调用方（归档）
    通常已经持有文档行锁，这里的重复加锁是同事务内的重入，不会自锁。

    重要：这里 **不重置 fencing_token**。fencing_token 只在重新领取时递增，
    取消任务只改变状态与租约归属。旧 Worker 恢复执行后仍持有原令牌，
    但由于任务状态已不是 processing，最终写回会被
    `_write_chunks_and_switch` / `fail_task` 的「状态 + 令牌」双重校验拒绝，
    因此不可能借取消动作「洗白」旧 Worker 的写回权限。
    """

    document = await _lock_document(db, tenant_id, document_id)
    if document is None:
        return 0
    # 先按 id 升序锁住该文档所有版本，避免与并发写回/失败收敛的加锁顺序冲突。
    await _lock_versions_for_document(db, tenant_id, document_id)
    tasks = await _lock_pending_tasks(
        db, tenant_id=tenant_id, document_id=document_id
    )
    for task in tasks:
        _cancel_task(task, reason="文档已归档，摄取任务取消。")
    return len(tasks)


async def get_vector_column_dimension(db: AsyncSession) -> int | None:
    """读取数据库中 embedding 列的真实维度。

    pgvector 的向量维度是建表时写进列类型（typmod）的结构信息，不由运行时
    配置决定。Worker 启动时用它和 ARK_EMBEDDING_DIMENSION 比对，可以阻止
    「只改了 .env 就以为数据库列变了维度」这类静默分叉：比对失败直接拒绝启动。
    """

    type_name = await db.scalar(
        text(
            "SELECT format_type(atttypid, atttypmod) "
            "FROM pg_attribute "
            "WHERE attrelid = 'knowledge_document_chunks'::regclass "
            "AND attname = 'embedding' AND NOT attisdropped"
        )
    )
    if not type_name:
        return None
    match = re.fullmatch(r"vector\((\d+)\)", str(type_name).strip())
    return int(match.group(1)) if match else None
