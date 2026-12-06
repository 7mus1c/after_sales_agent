"""文档摄取任务的状态机与并发控制。

任务生命周期：

    pending ──领取──▶ processing ──完成──▶ completed
       ▲                  │
       └──失败但未达上限──┤
                          └──达到上限──▶ failed

并发保护：
- 领取使用 SELECT ... FOR UPDATE SKIP LOCKED，多个 Worker 不会拿到同一条任务；
- 每次领取递增 fencing_token，旧 Worker 即使恢复执行也无法写回；
- lease_expires_at 过期后任务可以被重新领取，覆盖 Worker 崩溃场景。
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


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _safe_error(error: str) -> str:
    """裁剪错误摘要，去掉可能的多行堆栈。"""

    first_line = (error or "文档处理失败。").strip().splitlines()[0]
    return first_line[:ERROR_MAX_LENGTH]


async def claim_next_task(
    db: AsyncSession, *, lease_owner: str, lease_seconds: int
) -> KnowledgeIngestionTask | None:
    """领取一条可执行任务：普通待处理或租约已过期的处理中任务。"""

    now = func.statement_timestamp()
    # 已归档文档的任务绝不再被领取：归档会主动取消任务，这里是最后一道兜底，
    # 防止「归档与领取并发」时仍有 Worker 把已归档文档重新处理成 active。
    archived_documents = select(Document.id).where(
        Document.tenant_id == KnowledgeIngestionTask.tenant_id,
        Document.status == DocumentStatus.ARCHIVED,
    )
    eligible = (
        select(KnowledgeIngestionTask.id)
        .where(
            KnowledgeIngestionTask.attempts
            < KnowledgeIngestionTask.max_attempts,
            KnowledgeIngestionTask.document_id.not_in(archived_documents),
            or_(
                and_(
                    KnowledgeIngestionTask.status == IngestionTaskStatus.PENDING,
                    KnowledgeIngestionTask.next_attempt_at <= now,
                ),
                and_(
                    KnowledgeIngestionTask.status == IngestionTaskStatus.PROCESSING,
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
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )

    task = await db.scalar(
        update(KnowledgeIngestionTask)
        .where(KnowledgeIngestionTask.id == eligible)
        .values(
            status=IngestionTaskStatus.PROCESSING,
            attempts=KnowledgeIngestionTask.attempts + 1,
            lease_owner=lease_owner,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
            fencing_token=KnowledgeIngestionTask.fencing_token + 1,
            updated_at=now,
        )
        .returning(KnowledgeIngestionTask)
    )
    if task is None:
        return None

    # 版本进入 processing；已有生效版本的文档保持 active，旧版本仍可检索。
    await db.execute(
        update(DocumentVersion)
        .where(
            DocumentVersion.id == task.version_id,
            DocumentVersion.status.in_(
                [
                    DocumentVersionStatus.PENDING,
                    DocumentVersionStatus.FAILED,
                    DocumentVersionStatus.PROCESSING,
                ]
            ),
        )
        .values(status=DocumentVersionStatus.PROCESSING, error_message=None)
    )
    await db.execute(
        update(Document)
        .where(
            Document.id == task.document_id,
            Document.active_version_id.is_(None),
        )
        .values(status=DocumentStatus.PROCESSING, updated_at=now)
    )
    return task


async def fail_exhausted_tasks(db: AsyncSession) -> None:
    """把已经耗尽尝试次数、但仍留在队列里的任务收尾。

    Worker 在最后一次领取后崩溃时，任务会停在 processing；租约过期后
    claim 不会再领取它（attempts 已达上限），必须显式标记失败。
    """

    tasks = list(
        await db.scalars(
            select(KnowledgeIngestionTask)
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
            .with_for_update(skip_locked=True)
        )
    )
    for task in tasks:
        task.status = IngestionTaskStatus.FAILED
        task.lease_owner = None
        task.lease_expires_at = None
        task.last_error = task.last_error or "处理尝试次数已耗尽。"
        task.updated_at = _now()
        await _mark_version_failed(db, task, task.last_error)


async def _mark_version_failed(
    db: AsyncSession, task: KnowledgeIngestionTask, error: str
) -> None:
    """失败版本落地：版本失败；没有生效版本时文档也标记失败。"""

    await db.execute(
        update(DocumentVersion)
        .where(
            DocumentVersion.id == task.version_id,
            DocumentVersion.tenant_id == task.tenant_id,
        )
        .values(
            status=DocumentVersionStatus.FAILED,
            error_message=_safe_error(error),
        )
    )
    await db.execute(
        update(Document)
        .where(
            Document.id == task.document_id,
            Document.active_version_id.is_(None),
        )
        .values(status=DocumentStatus.FAILED, updated_at=func.clock_timestamp())
    )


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
    """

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

    locked.last_error = _safe_error(error)
    locked.lease_owner = None
    locked.lease_expires_at = None
    locked.updated_at = _now()

    if permanent or locked.attempts >= locked.max_attempts:
        locked.status = IngestionTaskStatus.FAILED
        await _mark_version_failed(db, locked, error)
        return "failed"

    locked.status = IngestionTaskStatus.PENDING
    locked.next_attempt_at = _now() + timedelta(seconds=retry_delay_seconds)
    # 版本回到 pending，清空上一轮错误摘要；任务保留 last_error 供排障。
    await db.execute(
        update(DocumentVersion)
        .where(
            DocumentVersion.id == locked.version_id,
            DocumentVersion.tenant_id == locked.tenant_id,
        )
        .values(status=DocumentVersionStatus.PENDING, error_message=None)
    )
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
) -> None:
    """归档/删除版本时取消未完成任务。"""

    await db.execute(
        update(KnowledgeIngestionTask)
        .where(
            KnowledgeIngestionTask.tenant_id == tenant_id,
            KnowledgeIngestionTask.version_id == version_id,
            KnowledgeIngestionTask.status.in_(
                [
                    IngestionTaskStatus.PENDING,
                    IngestionTaskStatus.PROCESSING,
                ]
            ),
        )
        .values(
            status=IngestionTaskStatus.CANCELLED,
            lease_owner=None,
            lease_expires_at=None,
            updated_at=func.clock_timestamp(),
        )
    )


async def cancel_tasks_for_document(
    db: AsyncSession, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> int:
    """归档文档时取消该文档全部未完成任务，并释放租约。

    重要：这里 **不重置 fencing_token**。fencing_token 只在重新领取时递增，
    取消任务只改变状态与租约归属。旧 Worker 恢复执行后仍持有原令牌，
    但由于任务状态已不是 processing，最终写回会被
    `_write_chunks_and_switch` / `fail_task` 的「状态 + 令牌」双重校验拒绝，
    因此不可能借取消动作「洗白」旧 Worker 的写回权限。

    调用方必须已经持有文档行锁（归档事务），保证取消与归档原子提交。
    """

    result = await db.execute(
        update(KnowledgeIngestionTask)
        .where(
            KnowledgeIngestionTask.tenant_id == tenant_id,
            KnowledgeIngestionTask.document_id == document_id,
            KnowledgeIngestionTask.status.in_(
                [
                    IngestionTaskStatus.PENDING,
                    IngestionTaskStatus.PROCESSING,
                ]
            ),
        )
        .values(
            status=IngestionTaskStatus.CANCELLED,
            lease_owner=None,
            lease_expires_at=None,
            last_error="文档已归档，摄取任务取消。",
            updated_at=func.clock_timestamp(),
        )
    )
    return int(result.rowcount or 0)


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
