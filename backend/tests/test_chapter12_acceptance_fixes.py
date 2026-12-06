"""第十二章验收修复：Outbox 原子性、Worker fencing、重新审批、API 语义与 Fake 支付。

全部使用真实 PostgreSQL 约束与事务，不通过 Mock 掩盖事务问题。
"""

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.adapters.payment import (
    FakeScenario,
    set_fake_query_unavailable,
    set_fake_scenario,
)
from app.models.approval import Approval, ApprovalStatus
from app.models.exchange import Exchange
from app.models.external_operation import ExternalOperation, OutboxEvent
from app.models.inventory import InventoryReservation
from app.models.refund import Refund, RefundStatus
from app.models.run_event import RunEvent, RunEventType
from app.models.tool_execution import ToolExecution
from app.models.workflow import AfterSalesWorkflow, WorkflowStatus, WorkflowStep
from app.services import (
    agent_run_service,
    approval_service,
    business_approval_service,
    exchange_service,
    external_operation_service,
    inventory_service,
    order_service,
    outbox_service,
    refund_service,
    run_event_service,
    tool_execution_service,
    workflow_service,
)
from app.workers import after_sales as after_sales_worker
from app.workers import outbox as outbox_worker
from tests.fixtures.database import TestSessionLocal

REFUNDS_URL = "/api/v1/refunds"
EXCHANGES_URL = "/api/v1/exchanges"


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(outbox_worker, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(after_sales_worker, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(
        after_sales_worker, "LEASE_OWNER", "acceptance-workflow-worker"
    )


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def _order(tenant_id, user_id, *, order_no="SO-ACC-1", amount="100.00"):
    async with TestSessionLocal() as db:
        return await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no=order_no,
            items=[
                {
                    "product_id": "p-1",
                    "sku": "SKU-1",
                    "name": "耳机",
                    "quantity": 1,
                    "unit_price": amount,
                }
            ],
        )


async def _running_run(tenant_id, user_id):
    async with TestSessionLocal() as db:
        run = await agent_run_service.enqueue_run(
            db, tenant_id, user_id, "验收测试", None
        )
        run_id = run.id
    async with TestSessionLocal.begin() as db:
        claimed = await agent_run_service.claim_next_run(db, 30)
    assert claimed is not None and claimed.id == run_id
    return run_id, claimed.attempt


async def _success_action(db, arguments, commit):
    return {"success": True, "ticket": {"id": str(uuid.uuid4())}}


def _tool_event(run_id, attempt, tool_name="create_ticket_tool"):
    return tool_execution_service.ToolEvent(
        run_id=run_id,
        attempt=attempt,
        tool_id=uuid.uuid4(),
        tool_name=tool_name,
    )


# ---------------------------------------------------------------------------
# 1. ToolExecution 与 RunEvent / Outbox 原子一致性
# ---------------------------------------------------------------------------


async def test_tool_execution_writes_run_event_and_outbox_atomically(
    test_tenant, test_user
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    run_id, attempt = await _running_run(tenant_id, user_id)
    event = _tool_event(run_id, attempt)

    async with TestSessionLocal() as db:
        output = await tool_execution_service.execute_once(
            db,
            tenant_id=tenant_id,
            run_id=run_id,
            attempt=attempt,
            tool_call_id="tc-atomic",
            tool_name=event.tool_name,
            arguments={},
            action=_success_action,
            tool_event=event,
        )
        assert output["success"] is True
        await db.commit()

    # 业务事务提交后 Worker 崩溃（尚未投递 Outbox）：事件已经不会丢。
    async with TestSessionLocal() as db:
        execution = await db.scalar(
            select(ToolExecution).where(
                ToolExecution.run_id == run_id,
                ToolExecution.tool_call_id == "tc-atomic",
            )
        )
        assert execution is not None
        assert execution.status == "succeeded"
        pending = await outbox_service.count_pending(db, tenant_id)
        assert pending == 1
        event_row = await db.scalar(
            select(RunEvent).where(
                RunEvent.run_id == run_id,
                RunEvent.tool_id == event.tool_id,
                RunEvent.event_type == RunEventType.TOOL_COMPLETED,
            )
        )
        assert event_row is not None and event_row.success is True
        assert event_row.logical_event_key.endswith("tool_completed")

    # Outbox Worker 补投：命中逻辑键去重，不产生第二条事件。
    await outbox_worker.process_outbox_once()

    async with TestSessionLocal() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(RunEvent)
            .where(
                RunEvent.run_id == run_id,
                RunEvent.tool_id == event.tool_id,
            )
        )
        assert count == 1
        pending = await outbox_service.count_pending(db, tenant_id)
        assert pending == 0
        # after_seq 语义保持不变：拿到最后一条 seq 之后没有新事件。
        last_seq = await db.scalar(
            select(func.max(RunEvent.seq)).where(RunEvent.run_id == run_id)
        )
        assert await run_event_service.list_run_events(db, run_id, after_seq=last_seq) == []


async def test_tool_execution_rollback_leaves_no_outbox_or_event(
    test_tenant, test_user
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    run_id, attempt = await _running_run(tenant_id, user_id)
    event = _tool_event(run_id, attempt, tool_name="create_refund_tool")

    async def broken_action(db, arguments, commit):
        raise RuntimeError("模拟事务中途失败")

    with pytest.raises(RuntimeError):
        async with TestSessionLocal() as db:
            await tool_execution_service.execute_once(
                db,
                tenant_id=tenant_id,
                run_id=run_id,
                attempt=attempt,
                tool_call_id="tc-rollback",
                tool_name=event.tool_name,
                arguments={},
                action=broken_action,
                tool_event=event,
            )
            await db.commit()

    async with TestSessionLocal() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(ToolExecution)
                .where(ToolExecution.tool_call_id == "tc-rollback")
            )
        ) == 0
        assert (
            await db.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.tenant_id == tenant_id)
            )
        ) == 0
        assert (
            await db.scalar(
                select(func.count())
                .select_from(RunEvent)
                .where(
                    RunEvent.run_id == run_id,
                    RunEvent.tool_id == event.tool_id,
                )
            )
        ) == 0


async def test_concurrent_outbox_delivery_creates_single_tool_event(
    test_tenant, test_user
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    run_id, attempt = await _running_run(tenant_id, user_id)
    event = _tool_event(run_id, attempt)

    async with TestSessionLocal() as db:
        await tool_execution_service.execute_once(
            db,
            tenant_id=tenant_id,
            run_id=run_id,
            attempt=attempt,
            tool_call_id="tc-concurrent",
            tool_name=event.tool_name,
            arguments={},
            action=_success_action,
            tool_event=event,
        )
        await db.commit()

    async with TestSessionLocal() as db:
        outbox_id = await db.scalar(
            select(OutboxEvent.id).where(OutboxEvent.tenant_id == tenant_id)
        )

    async def deliver():
        async with TestSessionLocal() as db:
            row = await outbox_service.get_for_update(db, outbox_id)
            await outbox_service.publish_event(db, row)
            await db.commit()

    await asyncio.gather(deliver(), deliver())

    async with TestSessionLocal() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(RunEvent)
            .where(
                RunEvent.run_id == run_id,
                RunEvent.logical_event_key.like(f"%{event.tool_id}%"),
            )
        )
        assert count == 1
        row = await db.get(OutboxEvent, outbox_id)
        assert row.status == "published"


# ---------------------------------------------------------------------------
# 2. Workflow Worker 失败写回 fencing
# ---------------------------------------------------------------------------


async def _workflow_for_pending_refund(tenant_id, user_id, order):
    async with TestSessionLocal() as db:
        refund = await refund_service.create_refund(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            amount=Decimal("10.00"),
            reason="fencing 测试",
            idempotency_key=f"fence-{uuid.uuid4().hex[:8]}",
        )
        workflow = await workflow_service.get_workflow(
            db, tenant_id, "refund", refund.id
        )
        await db.commit()
    return refund.id, workflow.id


async def test_stale_worker_failure_writeback_is_rejected(
    test_tenant, test_user
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-ACC-FENCE")
    _, workflow_id = await _workflow_for_pending_refund(tenant_id, user_id, order)

    async with TestSessionLocal() as db:
        claimed = await workflow_service.claim_workflows(
            db, lease_owner="old-worker", lease_seconds=60, limit=50
        )
        target = next(item for item in claimed if item.id == workflow_id)
        stale_token = target.fencing_token
        await db.commit()

    # 让旧租约过期，新 Worker 接管并递增 fencing_token。
    async with TestSessionLocal() as db:
        workflow = await db.get(AfterSalesWorkflow, workflow_id)
        workflow.lease_expires_at = workflow.created_at
        await db.commit()
    async with TestSessionLocal() as db:
        reclaimed = await workflow_service.claim_workflows(
            db, lease_owner="new-worker", lease_seconds=60, limit=50
        )
        assert any(item.id == workflow_id for item in reclaimed)
        await db.commit()

    # 旧 Worker 进入异常路径：写回必须被拒绝。
    await after_sales_worker._write_failure(
        workflow_id, stale_token, RuntimeError("stale-worker\nstacktrace-secret")
    )

    async with TestSessionLocal() as db:
        workflow = await db.get(AfterSalesWorkflow, workflow_id)
        assert workflow.lease_owner == "new-worker"
        assert workflow.retry_count == 0
        assert workflow.status == WorkflowStatus.PENDING
        assert workflow.last_error is None


async def test_failure_writeback_uses_safe_error_and_reaches_failed(
    test_tenant, test_user
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-ACC-FENCE-2")
    _, workflow_id = await _workflow_for_pending_refund(tenant_id, user_id, order)

    async with TestSessionLocal() as db:
        claimed = await workflow_service.claim_workflows(
            db,
            lease_owner=after_sales_worker.LEASE_OWNER,
            lease_seconds=60,
            limit=50,
        )
        target = next(item for item in claimed if item.id == workflow_id)
        token = target.fencing_token
        await db.commit()

    await after_sales_worker._write_failure(
        workflow_id,
        token,
        RuntimeError("provider down\nTraceback (most recent call last): secret"),
    )

    async with TestSessionLocal() as db:
        workflow = await db.get(AfterSalesWorkflow, workflow_id)
        assert workflow.retry_count == 1
        assert workflow.last_error == "provider down"
        assert "Traceback" not in (workflow.last_error or "")
        assert workflow.lease_owner is None

    # 达到最大重试次数后写回 FAILED（重新认领取得当前 token）。
    async with TestSessionLocal() as db:
        workflow = await db.get(AfterSalesWorkflow, workflow_id)
        workflow.retry_count = 2
        workflow.lease_expires_at = workflow.created_at
        await db.commit()
    async with TestSessionLocal() as db:
        claimed = await workflow_service.claim_workflows(
            db,
            lease_owner=after_sales_worker.LEASE_OWNER,
            lease_seconds=60,
            limit=50,
        )
        target = next(item for item in claimed if item.id == workflow_id)
        token = target.fencing_token
        await db.commit()

    await after_sales_worker._write_failure(
        workflow_id, token, RuntimeError("final failure")
    )

    async with TestSessionLocal() as db:
        workflow = await db.get(AfterSalesWorkflow, workflow_id)
        assert workflow.status == WorkflowStatus.FAILED
        assert workflow.current_step == WorkflowStep.FAILED
        assert workflow.last_error == "final failure"


# ---------------------------------------------------------------------------
# 3. 审批快照失效后的重新审批
# ---------------------------------------------------------------------------


async def _approved_business_approval(
    *, tenant_id, business_type, business_id, snapshot, requested_by
):
    async with TestSessionLocal() as db:
        approval = await business_approval_service.create_business_approval(
            db,
            tenant_id=tenant_id,
            business_type=business_type,
            business_id=business_id,
            title="原始业务审批",
            description=None,
            snapshot=snapshot,
            requested_by=requested_by,
        )
        await db.commit()
    return approval


async def test_refund_snapshot_stale_waits_reapproval_then_worker_completes(
    test_tenant, test_user, test_agent
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-ACC-REAPPROVE")

    async with TestSessionLocal() as db:
        refund = await refund_service.create_refund(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            amount=Decimal("30.00"),
            reason="商品损坏",
            idempotency_key="reapproval-key",
            require_approval=True,
        )
        snapshot = refund_service.approval_snapshot(refund, order)
        refund_id = refund.id
    old_approval = await _approved_business_approval(
        tenant_id=tenant_id,
        business_type="refund",
        business_id=refund_id,
        snapshot=snapshot,
        requested_by=user_id,
    )

    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=tenant_id,
            approver_id=test_agent["id"],
            approval_id=old_approval.id,
        )

    # 审批批准后业务数据发生变化：旧审批不能继续执行。
    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund_id)
        refund.version += 1
        await db.commit()

    async with TestSessionLocal() as db:
        old = await db.get(Approval, old_approval.id)
        with pytest.raises(refund_service.RefundConflict, match="必须重新审批"):
            await refund_service.assert_approval_snapshot(
                db,
                refund_id=refund_id,
                snapshot=snapshot,
                previous_approval=old,
            )
        await db.commit()

    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund_id)
        assert refund.status == RefundStatus.AWAITING_APPROVAL
        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == refund_id
            )
        )
        assert workflow.status == WorkflowStatus.WAITING_APPROVAL
        assert workflow.current_step == WorkflowStep.APPROVAL_STALE
        old = await db.get(Approval, old_approval.id)
        assert old.status == ApprovalStatus.CANCELLED
        new_approval = await business_approval_service.get_pending_business_approval(
            db, tenant_id=tenant_id, business_type="refund", business_id=refund_id
        )
        assert new_approval is not None
        assert new_approval.payload_snapshot["business_snapshot"]["business_version"] == 2
        new_approval_id = new_approval.id
        # 原审批不能再次授权
        with pytest.raises(approval_service.ApprovalConflict):
            await approval_service.approve(
                db,
                tenant_id=tenant_id,
                approver_id=test_agent["id"],
                approval_id=old_approval.id,
            )

    # 重新审批前 Worker 不执行退款，也不会把 Workflow 标成 FAILED。
    await after_sales_worker.process_workflow_once()
    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund_id)
        assert refund.status == RefundStatus.AWAITING_APPROVAL
        assert (
            await db.scalar(
                select(func.count())
                .select_from(ExternalOperation)
                .where(ExternalOperation.business_id == refund_id)
            )
        ) == 0

    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=tenant_id,
            approver_id=test_agent["id"],
            approval_id=new_approval_id,
        )

    await after_sales_worker.process_workflow_once()
    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund_id)
        assert refund.status == RefundStatus.SUCCEEDED
        assert refund.approval_id == new_approval_id
        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == refund_id
            )
        )
        assert workflow.status == WorkflowStatus.SUCCEEDED


async def test_exchange_snapshot_stale_does_not_reserve_until_reapproval(
    test_tenant, test_user, test_agent
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    async with TestSessionLocal() as db:
        order = await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no="SO-ACC-EX-REAPPROVE",
            items=[
                {
                    "product_id": "p-old",
                    "sku": "SKU-OLD",
                    "name": "旧款",
                    "quantity": 2,
                    "unit_price": "50.00",
                }
            ],
        )
        await inventory_service.set_stock(
            db, tenant_id=tenant_id, product_id="p-new", available_quantity=5
        )
        exchange = await exchange_service.create_exchange(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            sku="SKU-OLD",
            target_product_id="p-new",
            target_sku="SKU-NEW",
            quantity=2,
            reason="换新",
            idempotency_key="ex-reapproval",
            require_approval=True,
        )
        snapshot = exchange_service.approval_snapshot(exchange)
        exchange_id = exchange.id

    old_approval = await _approved_business_approval(
        tenant_id=tenant_id,
        business_type="exchange",
        business_id=exchange_id,
        snapshot=snapshot,
        requested_by=user_id,
    )
    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=tenant_id,
            approver_id=test_agent["id"],
            approval_id=old_approval.id,
        )

    # 审批后数量变化：旧审批失效，等待重新审批。
    async with TestSessionLocal() as db:
        exchange = await db.get(Exchange, exchange_id)
        exchange.version += 1
        await db.commit()

    await after_sales_worker.process_workflow_once()
    await after_sales_worker.process_workflow_once()

    async with TestSessionLocal() as db:
        exchange = await db.get(Exchange, exchange_id)
        assert exchange.status == "awaiting_approval"
        assert (
            await db.scalar(
                select(func.count())
                .select_from(InventoryReservation)
                .where(InventoryReservation.business_id == exchange_id)
            )
        ) == 0
        stock = await inventory_service.get_stock(
            db, tenant_id=tenant_id, product_id="p-new"
        )
        assert stock.available_quantity == 5
        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == exchange_id
            )
        )
        assert workflow.status == WorkflowStatus.WAITING_APPROVAL
        new_approval = await business_approval_service.get_pending_business_approval(
            db, tenant_id=tenant_id, business_type="exchange", business_id=exchange_id
        )
        assert new_approval is not None
        new_approval_id = new_approval.id

    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=tenant_id,
            approver_id=test_agent["id"],
            approval_id=new_approval_id,
        )
    await after_sales_worker.process_workflow_once()

    async with TestSessionLocal() as db:
        exchange = await db.get(Exchange, exchange_id)
        assert exchange.status == "succeeded"
        reservations = (
            await db.scalars(
                select(InventoryReservation).where(
                    InventoryReservation.business_id == exchange_id
                )
            )
        ).all()
        assert len(reservations) == 1
        stock = await inventory_service.get_stock(
            db, tenant_id=tenant_id, product_id="p-new"
        )
        assert stock.available_quantity == 3


# ---------------------------------------------------------------------------
# 4. API 与 Agent Tool 审批语义统一
# ---------------------------------------------------------------------------


async def test_api_created_refund_has_real_approval_entry(
    client, test_token, test_agent, test_user
):
    order = await _order(test_user["tenant_id"], test_user["id"], order_no="SO-ACC-API-1")
    response = await client.post(
        REFUNDS_URL,
        json={
            "order_id": str(order.id),
            "amount": "20.00",
            "reason": "API 退款",
        },
        headers=_auth(test_token),
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["status"] == "awaiting_approval"
    refund_id = payload["id"]

    async with TestSessionLocal() as db:
        approval = await db.scalar(
            select(Approval).where(
                Approval.business_type == "refund",
                Approval.business_id == refund_id,
                Approval.status == ApprovalStatus.PENDING,
            )
        )
        assert approval is not None
        assert approval.payload_snapshot["business_snapshot"]["refund_id"] == refund_id
        approval_id = approval.id

    # 未审批前 Worker 不得出款，也不得把申请标成失败。
    await after_sales_worker.process_workflow_once()
    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund_id)
        assert refund.status == RefundStatus.AWAITING_APPROVAL
        assert (
            await db.scalar(
                select(func.count())
                .select_from(ExternalOperation)
                .where(ExternalOperation.business_id == refund_id)
            )
        ) == 0

    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=test_user["tenant_id"],
            approver_id=test_agent["id"],
            approval_id=approval_id,
        )
    await after_sales_worker.process_workflow_once()

    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund_id)
        assert refund.status == RefundStatus.SUCCEEDED


async def test_api_created_exchange_does_not_reserve_without_approval(
    client, test_token, test_agent, test_user
):
    tenant_id, user_id = test_user["tenant_id"], test_user["id"]
    async with TestSessionLocal() as db:
        order = await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no="SO-ACC-API-2",
            items=[
                {
                    "product_id": "p-old",
                    "sku": "SKU-OLD",
                    "name": "旧款",
                    "quantity": 1,
                    "unit_price": "80.00",
                }
            ],
        )
        await inventory_service.set_stock(
            db, tenant_id=tenant_id, product_id="p-new", available_quantity=2
        )
        await db.commit()

    response = await client.post(
        EXCHANGES_URL,
        json={
            "order_id": str(order.id),
            "sku": "SKU-OLD",
            "target_product_id": "p-new",
            "target_sku": "SKU-NEW",
            "quantity": 1,
            "reason": "API 换货",
        },
        headers=_auth(test_token),
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["status"] == "awaiting_approval"
    exchange_id = payload["id"]

    await after_sales_worker.process_workflow_once()
    async with TestSessionLocal() as db:
        stock = await inventory_service.get_stock(
            db, tenant_id=tenant_id, product_id="p-new"
        )
        assert stock.available_quantity == 2
        assert (
            await db.scalar(
                select(func.count())
                .select_from(InventoryReservation)
                .where(InventoryReservation.business_id == exchange_id)
            )
        ) == 0
        approval_id = await db.scalar(
            select(Approval.id).where(
                Approval.business_type == "exchange",
                Approval.business_id == exchange_id,
                Approval.status == ApprovalStatus.PENDING,
            )
        )
        assert approval_id is not None

    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=tenant_id,
            approver_id=test_agent["id"],
            approval_id=approval_id,
        )
    await after_sales_worker.process_workflow_once()

    async with TestSessionLocal() as db:
        exchange = await db.get(Exchange, exchange_id)
        assert exchange.status == "succeeded"
        stock = await inventory_service.get_stock(
            db, tenant_id=tenant_id, product_id="p-new"
        )
        assert stock.available_quantity == 1


async def test_business_approval_rejection_cancels_original_document(
    test_tenant, test_user, test_agent
):
    """重新审批被拒绝：原业务单据取消，且始终没有执行退款。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-ACC-REJECT")

    async with TestSessionLocal() as db:
        refund = await refund_service.create_refund(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            amount=Decimal("15.00"),
            reason="将被拒绝",
            idempotency_key="reject-key",
            request_approval=True,
        )
        refund_id = refund.id
        approval_id = refund.approval_id

    async with TestSessionLocal() as db:
        rejected = await approval_service.reject(
            db,
            tenant_id=tenant_id,
            approver_id=test_agent["id"],
            approval_id=approval_id,
            reason="不符合退款政策",
        )
        assert rejected.status == ApprovalStatus.REJECTED

    await after_sales_worker.process_workflow_once()

    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund_id)
        assert refund.status == RefundStatus.CANCELLED
        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == refund_id
            )
        )
        assert workflow.status == WorkflowStatus.CANCELLED
        assert (
            await db.scalar(
                select(func.count())
                .select_from(ExternalOperation)
                .where(ExternalOperation.business_id == refund_id)
            )
        ) == 0


# ---------------------------------------------------------------------------
# 5. Fake Payment：查询不可用与退款请求结果分离
# ---------------------------------------------------------------------------


async def test_query_unavailable_keeps_unknown_until_query_recovers(
    test_tenant, test_user
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-ACC-PAY")

    async with TestSessionLocal() as db:
        refund = await refund_service.create_refund(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            amount=Decimal("40.00"),
            reason="支付场景",
            idempotency_key="pay-query-unavailable",
            require_approval=True,
        )
        await refund_service.mark_processing(db, refund)
        key = external_operation_service.stable_idempotency_key(
            "fake-pay", "refund", refund.id
        )
        set_fake_scenario(key, FakeScenario.QUERY_UNAVAILABLE)
        refund = await refund_service.process_refund(db, refund)
        assert refund.status == RefundStatus.UNKNOWN
        operation_id = refund.external_operation_id
        await db.commit()

    # 查询不可用：保持 UNKNOWN，不能当作成功或失败。
    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund.id)
        refund = await refund_service.process_refund(db, refund)
        assert refund.status == RefundStatus.UNKNOWN
        operation = await db.get(ExternalOperation, operation_id)
        assert operation.status == "unknown"
        assert "对账暂不可用" in (operation.last_error or "")
        await db.commit()

    # 只恢复查询接口，退款请求场景保持 QUERY_UNAVAILABLE（两个开关分离）。
    set_fake_query_unavailable(key, False)
    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund.id)
        refund = await refund_service.process_refund(db, refund)
        assert refund.status == RefundStatus.SUCCEEDED
        operation = await db.get(ExternalOperation, operation_id)
        assert operation.status == "succeeded"
        assert operation.attempt_count == 1
        await db.commit()
