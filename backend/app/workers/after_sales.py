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
from app.models.approval import ApprovalStatus
from app.models.exchange import Exchange, ExchangeStatus
from app.models.refund import Refund, RefundStatus
from app.models.workflow import BusinessType, WorkflowStatus, WorkflowStep
from app.observability import setup_worker_observability, shutdown_observability
from app.observability.health import dependency_probe_loop, stop_metrics_server
from app.observability.heartbeat import HeartbeatLoop
from app.services import (
    business_approval_service,
    exchange_service,
    refund_service,
    workflow_service,
)
from app.services.workflow_service import safe_error
from app.workers.lifecycle import DrainOutcome, GracefulShutdown

logger = logging.getLogger(__name__)

POLL_INTERVAL = 1
BATCH_SIZE = 5

LEASE_OWNER = f"after-sales:{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"


async def _load_approval(db, *, tenant_id, approval_id):
    """读取业务单据当前绑定的审批单（跨租户视为不存在）。"""

    return await business_approval_service.load_business_approval(
        db, tenant_id=tenant_id, approval_id=approval_id
    )


def _approval_snapshot(approval) -> dict:
    payload = approval.payload_snapshot or {}
    snapshot = payload.get("business_snapshot")
    return snapshot if isinstance(snapshot, dict) else {}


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
        # 尚未提交审批的申请：不得出款，也不判定失败，等审批入口推进。
        return WorkflowStep.CREATED, WorkflowStatus.WAITING_APPROVAL

    if refund.status == RefundStatus.AWAITING_APPROVAL:
        approval = await _load_approval(
            db, tenant_id=refund.tenant_id, approval_id=refund.approval_id
        )
        if approval is None or approval.status == ApprovalStatus.PENDING:
            return WorkflowStep.AWAITING_APPROVAL, WorkflowStatus.WAITING_APPROVAL
        if approval.status != ApprovalStatus.APPROVED:
            await refund_service.cancel(
                db,
                refund,
                code="approval_terminated",
                message="审批未通过，退款已取消",
            )
            return WorkflowStep.CANCELLED, WorkflowStatus.CANCELLED
        try:
            refund = await refund_service.assert_approval_snapshot(
                db,
                refund_id=refund.id,
                snapshot=_approval_snapshot(approval),
                previous_approval=approval,
            )
        except refund_service.RefundConflict:
            # 审批后业务数据再次变化：Workflow 已进入等待重新审批，不能失败。
            return WorkflowStep.APPROVAL_STALE, WorkflowStatus.WAITING_APPROVAL
        refund = await refund_service.mark_processing(
            db, refund, approval_id=approval.id
        )
        refund = await refund_service.process_refund(db, refund)
        return _refund_outcome(refund)

    if refund.status in (RefundStatus.PROCESSING, RefundStatus.UNKNOWN):
        refund = await refund_service.process_refund(db, refund)
        return _refund_outcome(refund)
    if refund.status == RefundStatus.SUCCEEDED:
        return WorkflowStep.COMPLETED, WorkflowStatus.SUCCEEDED
    if refund.status == RefundStatus.CANCELLED:
        return WorkflowStep.CANCELLED, WorkflowStatus.CANCELLED
    return WorkflowStep.FAILED, WorkflowStatus.FAILED


def _refund_outcome(refund: Refund) -> tuple[str, str]:
    if refund.status == RefundStatus.SUCCEEDED:
        return WorkflowStep.COMPLETED, WorkflowStatus.SUCCEEDED
    if refund.status == RefundStatus.FAILED:
        return WorkflowStep.FAILED, WorkflowStatus.FAILED
    if refund.status == RefundStatus.CANCELLED:
        return WorkflowStep.CANCELLED, WorkflowStatus.CANCELLED
    return WorkflowStep.EXECUTING_EXTERNAL, WorkflowStatus.RUNNING


async def _dispatch_exchange(db, business_id: UUID) -> tuple[str, str]:
    exchange = await db.scalar(
        select(Exchange)
        .where(Exchange.id == business_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if exchange is None:
        return WorkflowStep.FAILED, WorkflowStatus.FAILED

    if exchange.status == ExchangeStatus.PENDING:
        # 缺少审批授权：绝不直接预留库存，也不判定失败。
        return WorkflowStep.CREATED, WorkflowStatus.WAITING_APPROVAL

    if exchange.status == ExchangeStatus.AWAITING_APPROVAL:
        approval = await _load_approval(
            db, tenant_id=exchange.tenant_id, approval_id=exchange.approval_id
        )
        if approval is None or approval.status == ApprovalStatus.PENDING:
            return WorkflowStep.AWAITING_APPROVAL, WorkflowStatus.WAITING_APPROVAL
        if approval.status != ApprovalStatus.APPROVED:
            await exchange_service.cancel(
                db,
                exchange,
                code="approval_terminated",
                message="审批未通过，换货已取消",
            )
            return WorkflowStep.CANCELLED, WorkflowStatus.CANCELLED
        try:
            exchange = await exchange_service.assert_approval_snapshot(
                db,
                exchange_id=exchange.id,
                snapshot=_approval_snapshot(approval),
                previous_approval=approval,
            )
        except exchange_service.ExchangeConflict:
            return WorkflowStep.APPROVAL_STALE, WorkflowStatus.WAITING_APPROVAL
        await exchange_service.process_exchange(
            db, exchange, approval_id=approval.id
        )
        return WorkflowStep.COMPLETED, WorkflowStatus.SUCCEEDED

    if exchange.status in (ExchangeStatus.RESERVED, ExchangeStatus.PROCESSING):
        await exchange_service.process_exchange(db, exchange)
        return WorkflowStep.COMPLETED, WorkflowStatus.SUCCEEDED
    if exchange.status == ExchangeStatus.SUCCEEDED:
        return WorkflowStep.COMPLETED, WorkflowStatus.SUCCEEDED
    if exchange.status == ExchangeStatus.CANCELLED:
        return WorkflowStep.CANCELLED, WorkflowStatus.CANCELLED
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
                advanced = await workflow_service.advance(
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
                if advanced is None:
                    # 租约已被新 Worker 接管：放弃本次写回。
                    await db.rollback()
                    continue
                await db.commit()
            except Exception as exc:  # noqa: BLE001 - 失败需要落库并退避
                logger.exception("Workflow %s 推进失败", workflow_id)
                await db.rollback()
                await _write_failure(
                    workflow_id, fencing_token, exc
                )
    return len(work)


async def _write_failure(
    workflow_id: UUID, fencing_token: int, exc: Exception
) -> None:
    """异常写回：必须先校验 fencing_token / lease_owner，旧 Worker 直接放弃。

    错误只保存安全摘要（单行、限长），不写入原始堆栈或供应商报文。
    """

    # 记录异常类型即可定位问题，不把堆栈写进数据库。
    logger.warning(
        "Workflow %s 失败写回准备：%s", workflow_id, type(exc).__name__
    )
    async with AsyncSessionLocal() as retry_db:
        try:
            if not await workflow_service.assert_fence(
                retry_db, workflow_id, fencing_token, LEASE_OWNER
            ):
                # 租约已被接管：旧 Worker 不得覆盖新 Worker 的状态。
                await retry_db.rollback()
                return
            workflow = await workflow_service.lock_workflow(retry_db, workflow_id)
            if workflow is None:
                await retry_db.rollback()
                return
            attempts = workflow.retry_count + 1
            if attempts >= settings.AGENT_RECOVERY_MAX_ATTEMPTS:
                advanced = await workflow_service.advance(
                    retry_db,
                    workflow.id,
                    step=WorkflowStep.FAILED,
                    status=WorkflowStatus.FAILED,
                    error=safe_error(str(exc)),
                    increment_retry=True,
                    fencing_token=fencing_token,
                    lease_owner=LEASE_OWNER,
                )
            else:
                advanced = await workflow_service.advance(
                    retry_db,
                    workflow.id,
                    error=safe_error(str(exc)),
                    increment_retry=True,
                    retry_backoff_seconds=5,
                    fencing_token=fencing_token,
                    lease_owner=LEASE_OWNER,
                )
            if advanced is None:
                await retry_db.rollback()
                return
            await retry_db.commit()
        except Exception:  # noqa: BLE001 - 写回失败不能影响下一轮扫描
            await retry_db.rollback()
            logger.exception("Workflow %s 失败写回异常", workflow_id)


async def serve(shutdown: GracefulShutdown | None = None) -> None:
    """主循环：收到退出信号后停止领取，完成当前 Workflow 后退出。"""

    shutdown = shutdown or GracefulShutdown()
    shutdown.install()
    # 观测接入：/healthz 基于心跳判定存活，/metrics 供 Prometheus 抓取。
    # 端口被占用（本地多 Worker 共跑）时只告警，不阻断业务。
    health, metrics_server = setup_worker_observability(engine)
    probe_task = asyncio.create_task(dependency_probe_loop(engine))
    heartbeat = HeartbeatLoop(health)
    await heartbeat.start()
    logger.info("After-sales Workflow Worker started")
    try:
        while not shutdown.requested:
            try:
                outcome, processed = await shutdown.drain(process_workflow_once())
                if outcome == DrainOutcome.TIMEOUT:
                    # 当前 Workflow 被取消：租约过期后由其他 Worker 接管，
                    # 退款/换货推进本身具备幂等与 fencing 保护，直接退出。
                    return
                if processed == 0:
                    # 可中断空闲等待：信号到达时立即进入退出流程。
                    await shutdown.wait(POLL_INTERVAL)
            except SQLAlchemyError:
                logger.exception("Workflow Worker 数据库操作失败")
                await shutdown.wait(POLL_INTERVAL)
    finally:
        await heartbeat.stop()
        probe_task.cancel()
        try:
            await probe_task
        except asyncio.CancelledError:
            pass
        stop_metrics_server(metrics_server)
        await engine.dispose()
        shutdown_observability()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
