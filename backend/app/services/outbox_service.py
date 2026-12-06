"""事务性 Outbox：业务事务内写事件，Worker 事务外可靠投递。

保证：
1. 业务变更与 OutboxEvent 同一事务提交，业务回滚时 Outbox 不存在；
2. Worker 崩溃后，未投递的 Outbox 仍会被下一次扫描认领；
3. 投递幂等：RunEvent 以 logical_event_key 唯一约束去重，重复投递不新增事件；
4. 不合并 ToolExecution 与 RunEvent，两者职责保持不变。
"""

import logging
from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.external_operation import OutboxEvent, OutboxStatus
from app.models.run_event import RunEventType
from app.services import run_event_service
from app.services.workflow_service import safe_error

logger = logging.getLogger(__name__)

MAX_OUTBOX_ATTEMPTS = 5


async def enqueue(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    aggregate_type: str,
    aggregate_id: UUID,
    event_type: str,
    logical_key: str,
    payload: dict,
) -> OutboxEvent:
    """在业务事务内写入一条 Outbox 事件，事务由调用方提交。

    同一逻辑事件重复入队时命中唯一约束，返回已有记录，不会产生第二条。
    """

    statement = (
        insert(OutboxEvent)
        .values(
            tenant_id=tenant_id,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            event_type=event_type,
            logical_key=logical_key,
            payload=payload,
            status=OutboxStatus.PENDING,
        )
        .on_conflict_do_nothing(constraint="uq_outbox_logical_event")
        .returning(OutboxEvent)
    )
    event = await db.scalar(statement)
    if event is not None:
        return event

    return await db.scalar(
        select(OutboxEvent).where(
            OutboxEvent.tenant_id == tenant_id,
            OutboxEvent.aggregate_type == aggregate_type,
            OutboxEvent.aggregate_id == aggregate_id,
            OutboxEvent.event_type == event_type,
            OutboxEvent.logical_key == logical_key,
        )
    )


async def claim_pending(
    db: AsyncSession, *, limit: int = 20
) -> list[OutboxEvent]:
    """认领待投递事件（FOR UPDATE SKIP LOCKED），调用方提交后立即投递。

    Postgres 的 SKIP LOCKED 保证多个 Outbox Worker 可以并行扫描，
    同一事件只会落到一个 Worker 手里。
    """

    now = func.clock_timestamp()
    return list(
        await db.scalars(
            select(OutboxEvent)
            .where(
                OutboxEvent.status == OutboxStatus.PENDING,
                or_(
                    OutboxEvent.next_retry_at.is_(None),
                    OutboxEvent.next_retry_at <= now,
                ),
            )
            .order_by(OutboxEvent.created_at, OutboxEvent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    )


async def get_for_update(db: AsyncSession, event_id: UUID) -> OutboxEvent | None:
    """锁定单条事件，供投递前二次确认状态。"""

    return await db.scalar(
        select(OutboxEvent)
        .where(OutboxEvent.id == event_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _run_event_kwargs(payload: dict) -> dict:
    """把 Outbox payload 还原成 RunEvent 的写入参数。"""

    return {
        "event_type": RunEventType(payload["event_type"]),
        "attempt": int(payload["attempt"]),
        "status": (
            payload.get("status") if payload.get("status") is not None else None
        ),
        "error": payload.get("error"),
        "step_id": (
            UUID(str(payload["step_id"])) if payload.get("step_id") else None
        ),
        "step_name": payload.get("step_name"),
        "tool_id": (
            UUID(str(payload["tool_id"])) if payload.get("tool_id") else None
        ),
        "tool_name": payload.get("tool_name"),
        "success": payload.get("success"),
        "error_type": payload.get("error_type"),
        "approval_id": (
            UUID(str(payload["approval_id"]))
            if payload.get("approval_id")
            else None
        ),
    }


async def publish_event(db: AsyncSession, event: OutboxEvent) -> bool:
    """投递一条 Outbox 事件，事务由调用方控制。

    payload.target = run_event 时写入 RunEvent；其他事件只做持久化确认。
    返回 True 表示已投递（包括重复投递被去重的情况）。
    """

    payload = event.payload or {}
    if payload.get("target") == "run_event":
        run_id = payload.get("run_id")
        if not run_id:
            raise ValueError("run_event 类型的 Outbox 事件缺少 run_id")
        await run_event_service.record_logical_event(
            db,
            UUID(str(run_id)),
            logical_event_key=event.logical_key,
            **_run_event_kwargs(payload),
        )

    now = await db.scalar(select(func.clock_timestamp()))
    event.status = OutboxStatus.PUBLISHED
    event.published_at = now
    event.next_retry_at = None
    await db.flush()
    return True


async def mark_failed(
    db: AsyncSession, event: OutboxEvent, error: Exception | str, retry_delay_seconds: int
) -> None:
    """记录投递失败：未达上限回到待投递，达到上限标记 failed。"""

    event.retry_count += 1
    if event.retry_count >= MAX_OUTBOX_ATTEMPTS:
        event.status = OutboxStatus.FAILED
        event.next_retry_at = None
    else:
        event.next_retry_at = await db.scalar(
            select(func.clock_timestamp())
        ) + timedelta(seconds=retry_delay_seconds)
    logger.warning("Outbox 事件 %s 投递失败：%s", event.id, safe_error(str(error)))
    await db.flush()


async def count_pending(db: AsyncSession, tenant_id: UUID) -> int:
    return await db.scalar(
        select(func.count())
        .select_from(OutboxEvent)
        .where(
            OutboxEvent.tenant_id == tenant_id,
            OutboxEvent.status == OutboxStatus.PENDING,
        )
    )
