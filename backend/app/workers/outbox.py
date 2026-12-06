"""Outbox Worker：把业务事务内写入的事件可靠投递到 RunEvent。

崩溃安全：投递与状态更新在同一事务；投递失败会递增 retry_count 并推迟重试。
重复投递安全：RunEvent 的 (run_id, logical_event_key) 唯一约束保证只落一次。
"""

import asyncio
import logging

from sqlalchemy.exc import SQLAlchemyError

from app.db.session import AsyncSessionLocal, engine
from app.services import outbox_service

logger = logging.getLogger(__name__)

POLL_INTERVAL = 1
BATCH_SIZE = 20
RETRY_DELAY_SECONDS = 5


async def process_outbox_once(limit: int = BATCH_SIZE) -> int:
    """认领并投递一批事件；返回本次处理的事件数量。"""

    async with AsyncSessionLocal() as db:
        events = await outbox_service.claim_pending(db, limit=limit)
        event_ids = [event.id for event in events]
        # 先提交认领，让行锁尽快释放；随后逐条投递。
        await db.commit()

    delivered = 0
    for event_id in event_ids:
        async with AsyncSessionLocal() as db:
            try:
                event = await outbox_service.get_for_update(db, event_id)
                if event is None:
                    await db.rollback()
                    continue
                await outbox_service.publish_event(db, event)
                await db.commit()
                delivered += 1
            except Exception as exc:  # noqa: BLE001 - 投递失败需要落库重试
                logger.warning("Outbox 事件 %s 投递失败：%s", event_id, exc)
                await db.rollback()
                async with AsyncSessionLocal() as retry_db:
                    event = await outbox_service.get_for_update(retry_db, event_id)
                    if event is not None:
                        await outbox_service.mark_failed(
                            retry_db, event, exc, RETRY_DELAY_SECONDS
                        )
                    await retry_db.commit()
    return delivered


async def serve() -> None:
    logger.info("Outbox Worker started")
    try:
        while True:
            try:
                delivered = await process_outbox_once()
                if delivered == 0:
                    await asyncio.sleep(POLL_INTERVAL)
            except SQLAlchemyError:
                logger.exception("Outbox Worker 数据库操作失败")
                await asyncio.sleep(POLL_INTERVAL)
            except Exception:  # noqa: BLE001 - 单轮异常不退出进程
                logger.exception("Outbox Worker 处理异常")
                await asyncio.sleep(POLL_INTERVAL)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
