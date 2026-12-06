"""售后 Workflow Worker：按数据库状态恢复退款 / 换货 / 投诉的推进。

设计要点：
1. 认领使用 FOR UPDATE SKIP LOCKED + 租约 + fencing_token（复用第十一章思路）；
2. 每一步都重新读取业务单据，Worker 崩溃重启后不会丢失进度；
3. 失败计入 retry_count 并退避，达到上限后 Workflow 置 failed；
4. 已成功的业务单据重复处理是幂等的（退款直接返回、库存预留幂等）。
"""

import asyncio
import logging
import os
import socket
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.db.session import AsyncSessionLocal, engine
from app.models.exchange import Exchange, ExchangeStatus
from app.models.refund import Refund, RefundStatus
from app.models.workflow import BusinessType, WorkflowStatus, WorkflowStep
from app.services import refund_service, workflow_service

logger = logging.getLogger(__name__)

POLL_INTERVAL = 1
BATCH_SIZE = 5

LEASE_OWNER = f"after-sales:{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"


async def _dispatch_refund(db, business_id: UUID) -> tuple[str, str]:
    """推进退款，返回 (step, status)。"""

    refund = await db.scalar(
        select(Refund)
        .where(Refund.id == business_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if refund is None:
        return WorkflowStep.FAILED, WorkflowStatus.FAILED

    if refund.status == RefundStatus.PENDING:
        # API 直接创建的退款需要等待审批入口，暂不推进。
        return WorkflowStep.AWAITING_APPROVAL, WorkflowStatus.WAITING_APPROVAL
    if refund.status in (RefundStatus.PROCESSING, RefundStatus.UNKNOWN):
        refund = await refund_service.process_refund(db, refund)
        if refund.status == RefundStatus.SUCCEEDED:
            return WorkflowStep.COMPLETED, WorkflowStatus.SUCCEEDED
        if refund.status == RefundStatus.FAILED:
            return WorkflowStep.FAILED, WorkflowStatus.FAILED
        return WorkflowStep.EXECUTING_EXTERNAL, WorkflowStatus.RUNNING
    if refund.status == RefundStatus.SUCCEEDED:
        return WorkflowStep.COMPLETED, WorkflowStatus.SUCCEEDED
    if refund.status == RefundStatus.CANCELLED:
        return WorkflowStep.CANCELLED, WorkflowStatus.CANCELLED
    return WorkflowStep.FAILED, WorkflowStatus.FAILED


async def _dispatch_exchange(db, business_id: UUID) -> tuple[str, str]:
    from app.services import exchange_service

    exchange = await db.scalar(
        select(Exchange)
        .where(Exchange.id == business_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if exchange is None:
        return WorkflowStep.FAILED, WorkflowStatus.FAILED

    if exchange.status in (
        ExchangeStatus.PENDING,
        ExchangeStatus.RESERVED,
        ExchangeStatus.PROCESSING,
    ):
        await exchange_service.process_exchange(db, exchange)
        return WorkflowStep.COMPLETED, WorkflowStatus.SUCCEEDED
    if exchange.status == ExchangeStatus.SUCCEEDED:
        return WorkflowStep.COMPLETED, WorkflowStatus.SUCCEEDED
    if exchange.status == ExchangeStatus.CANCELLED:
        return WorkflowStep.CANCELLED, WorkflowStatus.CANCELLED
    if exchange.status == ExchangeStatus.AWAITING_APPROVAL:
        return WorkflowStep.AWAITING_APPROVAL, WorkflowStatus.WAITING_APPROVAL
    return WorkflowStep.FAILED, WorkflowStatus.FAILED


async def _dispatch(db, workflow) -> tuple[str, str]:
    if workflow.business_type == BusinessType.REFUND:
        return await _dispatch_refund(db, workflow.business_id)
    if workflow.business_type == BusinessType.EXCHANGE:
        return await _dispatch_exchange(db, workflow.business_id)
    # 投诉没有异步外部步骤：保持原状态即可。
    return workflow.current_step, workflow.status


async def process_workflow_once(limit: int = BATCH_SIZE) -> int:
    """认领并推进一批 Workflow，返回处理数量。"""

    async with AsyncSessionLocal() as db:
        claimed = await workflow_service.claim_workflows(
            db,
            lease_owner=LEASE_OWNER,
            lease_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS,
            limit=limit,
        )
        work = [(workflow.id, workflow.fencing_token) for workflow in claimed]
        await db.commit()

    for workflow_id, fencing_token in work:
        async with AsyncSessionLocal() as db:
            try:
                if not await workflow_service.assert_fence(
                    db, workflow_id, fencing_token, LEASE_OWNER
                ):
                    await db.rollback()
                    continue
                workflow = await workflow_service.lock_workflow(db, workflow_id)
                if workflow is None:
                    await db.rollback()
                    continue
                step, status = await _dispatch(db, workflow)
                await workflow_service.advance(
                    db,
                    workflow.id,
                    step=step,
                    status=status,
                    error=(
                        "业务处理失败，请查看服务日志"
                        if status == WorkflowStatus.FAILED
                        else None
                    ),
                    fencing_token=fencing_token,
                    lease_owner=LEASE_OWNER,
                )
                await db.commit()
            except Exception as exc:  # noqa: BLE001 - 失败需要落库并退避
                logger.exception("Workflow %s 推进失败", workflow_id)
                await db.rollback()
                async with AsyncSessionLocal() as retry_db:
                    workflow = await workflow_service.lock_workflow(
                        retry_db, workflow_id
                    )
                    if workflow is not None:
                        attempts = workflow.retry_count + 1
                        if attempts >= settings.AGENT_RECOVERY_MAX_ATTEMPTS:
                            await workflow_service.advance(
                                retry_db,
                                workflow.id,
                                step=WorkflowStep.FAILED,
                                status=WorkflowStatus.FAILED,
                                error=str(exc),
                                increment_retry=True,
                            )
                        else:
                            await workflow_service.advance(
                                retry_db,
                                workflow.id,
                                error=str(exc),
                                increment_retry=True,
                                retry_backoff_seconds=5,
                            )
                    await retry_db.commit()
    return len(work)


async def serve() -> None:
    logger.info("After-sales Workflow Worker started")
    try:
        while True:
            try:
                processed = await process_workflow_once()
                if processed == 0:
                    await asyncio.sleep(POLL_INTERVAL)
            except SQLAlchemyError:
                logger.exception("Workflow Worker 数据库操作失败")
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
