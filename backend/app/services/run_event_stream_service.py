"""Run 事件 SSE 订阅。

以 run_events 表为事实来源轮询；每轮用独立短生命周期 Session 查询并格式化，
关闭 Session 之后才把数据交给响应流。终态的关闭判定以 Run 当前状态为准。
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import TypeAlias
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import AsyncSessionLocal
from app.models.agent_run import AgentRunStatus
from app.models.run_event import RunEvent
from app.services import agent_run_service, run_event_service

POLL_INTERVAL = 0.5
HEARTBEAT_INTERVAL = 15.0
BATCH_SIZE = 100

TERMINAL_STATUSES = frozenset(
    {
        AgentRunStatus.COMPLETED,
        AgentRunStatus.FAILED,
        AgentRunStatus.CANCELLED,
    }
)

SessionFactory: TypeAlias = Callable[[], AsyncSession]
DisconnectCheck: TypeAlias = Callable[[], Awaitable[bool]]

HEARTBEAT_FRAME = ": heartbeat\n\n"


@dataclass(frozen=True)
class StreamContext:
    """认证阶段产出、供生成器使用的不可变身份上下文。"""

    tenant_id: UUID
    user_id: UUID
    run_id: UUID


def get_session_factory() -> SessionFactory:
    """返回生产 Session 工厂。测试可替换本模块的 AsyncSessionLocal。"""

    return AsyncSessionLocal


def format_event(event: RunEvent) -> str:
    """把 ORM 事件转成完整 SSE 帧，字段稳定，不依赖 ORM 序列化。"""

    payload = {
        "run_id": str(event.run_id),
        "seq": event.seq,
        "event_type": event.event_type,
        "status": event.status,
        "attempt": event.attempt,
        "error": event.error,
        "step_id": str(event.step_id) if event.step_id else None,
        "step_name": event.step_name,
        "tool_id": str(event.tool_id) if event.tool_id else None,
        "tool_name": event.tool_name,
        "success": event.success,
        "error_type": event.error_type,
        "approval_id": str(event.approval_id) if event.approval_id else None,
        # 知识检索事件的专属字段；其他事件为 null。
        "knowledge_search_id": (
            str(event.knowledge_search_id) if event.knowledge_search_id else None
        ),
        "hit_count": event.hit_count,
        "created_at": event.created_at.isoformat(),
    }
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event.seq}\nevent: run_event\ndata: {data}\n\n"


async def _drain_events(
    context: StreamContext,
    after_seq: int,
    factory: SessionFactory,
    batch_size: int,
    is_disconnected: DisconnectCheck,
) -> AsyncIterator[str]:
    """Run 已终态后逐批排空剩余事件，每批使用独立短 Session。"""

    cursor = after_seq
    while True:
        if await is_disconnected():
            return
        async with factory() as db:
            events = await run_event_service.list_run_events(
                db, context.run_id, after_seq=cursor, limit=batch_size
            )
            packed = [(format_event(event), event.seq) for event in events]
        for frame, seq in packed:
            yield frame
            cursor = seq
        if len(packed) < batch_size:
            return


async def stream_run_events(
    context: StreamContext,
    *,
    after_seq: int,
    is_disconnected: DisconnectCheck,
    session_factory: SessionFactory | None = None,
    poll_interval: float = POLL_INTERVAL,
    heartbeat_interval: float = HEARTBEAT_INTERVAL,
    batch_size: int = BATCH_SIZE,
) -> AsyncIterator[str]:
    """按序号推送事件，直到 Run 终态无剩余事件、Run 被删除或客户端断开。"""

    factory = session_factory or get_session_factory()
    last_seq = after_seq
    clock = asyncio.get_running_loop().time
    last_emit = clock()

    while True:
        if await is_disconnected():
            return

        # 一轮查询：短 Session 内取事件和状态并转成纯文本，关闭后才发送。
        async with factory() as db:
            events = await run_event_service.list_run_events(
                db, context.run_id, after_seq=last_seq, limit=batch_size
            )
            packed = [(format_event(event), event.seq) for event in events]
            run = await agent_run_service.get_run(
                db, context.tenant_id, context.user_id, context.run_id
            )
            status = run.status if run is not None else None

        for frame, seq in packed:
            yield frame
            last_seq = seq
        if packed:
            last_emit = clock()

        # 关闭依据只能是 Run 当前状态；本批含终态事件本身不足以结束流。
        if status is None:
            # Run 已删除（事件随外键级联删除），继续轮询没有意义。
            return
        if status in TERMINAL_STATUSES:
            # 状态和事件同事务提交；仍用新 Session 排空，消除读取时序竞态。
            async for frame in _drain_events(
                context, last_seq, factory, batch_size, is_disconnected
            ):
                yield frame
            return

        now = clock()
        if now - last_emit >= heartbeat_interval:
            yield HEARTBEAT_FRAME
            # 心跳不推进 last_seq，也不占用轮询间隔。
            last_emit = now
            continue
        await asyncio.sleep(poll_interval)
