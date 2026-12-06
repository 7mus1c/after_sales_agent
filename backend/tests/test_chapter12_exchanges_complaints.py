"""第十二章：换货库存幂等、并发，投诉审计与 Workflow Worker 恢复。"""

import asyncio
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.adapters.payment import FakeScenario, set_fake_scenario
from app.models.exchange import Exchange, ExchangeStatus
from app.models.inventory import InventoryReservation
from app.models.refund import Refund
from app.models.workflow import AfterSalesWorkflow, WorkflowStatus
from app.services import (
    complaint_service,
    exchange_service,
    external_operation_service,
    inventory_service,
    order_service,
    refund_service,
    workflow_service,
)
from app.workers import after_sales as after_sales_worker
from tests.fixtures.database import TestSessionLocal


async def _order(tenant_id, user_id, order_no="SO-EX-1"):
    async with TestSessionLocal() as db:
        return await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no=order_no,
            items=[
                {
                    "product_id": "p-old",
                    "sku": "SKU-OLD",
                    "name": "旧款耳机",
                    "quantity": 2,
                    "unit_price": "50.00",
                }
            ],
        )


async def test_exchange_inventory_reservation_is_idempotent(
    test_tenant, test_user
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id)

    async with TestSessionLocal() as db:
        await inventory_service.set_stock(
            db, tenant_id=tenant_id, product_id="p-new", available_quantity=10
        )
        await db.commit()

    async with TestSessionLocal() as db:
        exchange = await exchange_service.create_exchange(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            sku="SKU-OLD",
            target_product_id="p-new",
            target_sku="SKU-NEW",
            quantity=2,
            reason="换新款",
            idempotency_key="ex-key-1",
        )

    # 重复执行（Worker 重试）不会重复扣减库存
    for _ in range(2):
        async with TestSessionLocal() as db:
            exchange = await db.get(Exchange, exchange.id)
            exchange = await exchange_service.process_exchange(db, exchange)
            await db.commit()
        assert exchange.status == ExchangeStatus.SUCCEEDED

    async with TestSessionLocal() as db:
        reservations = (
            await db.scalars(
                select(InventoryReservation).where(
                    InventoryReservation.business_id == exchange.id
                )
            )
        ).all()
        assert len(reservations) == 1
        stock = await inventory_service.get_stock(
            db, tenant_id=tenant_id, product_id="p-new"
        )
        assert stock.available_quantity == 8
        assert stock.reserved_quantity == 2


async def test_exchange_concurrent_stock_reservation_never_oversells(
    test_tenant, test_user
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-EX-2")

    async with TestSessionLocal() as db:
        await inventory_service.set_stock(
            db, tenant_id=tenant_id, product_id="p-new", available_quantity=1
        )
        await db.commit()

    exchanges = []
    for index in range(2):
        async with TestSessionLocal() as db:
            exchanges.append(
                await exchange_service.create_exchange(
                    db,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    order_id=order.id,
                    sku="SKU-OLD",
                    target_product_id="p-new",
                    target_sku="SKU-NEW",
                    quantity=1,
                    reason=f"并发换货 {index}",
                    idempotency_key=f"ex-concurrent-{index}",
                )
            )

    async def reserve(exchange_id):
        try:
            async with TestSessionLocal() as db:
                exchange = await db.get(Exchange, exchange_id)
                await exchange_service.process_exchange(db, exchange)
                await db.commit()
            return "ok"
        except ValueError as exc:
            return f"rejected:{exc}"

    results = await asyncio.gather(*(reserve(item.id) for item in exchanges))
    assert sorted(result.split(":")[0] for result in results) == ["ok", "rejected"]

    async with TestSessionLocal() as db:
        stock = await inventory_service.get_stock(
            db, tenant_id=tenant_id, product_id="p-new"
        )
        assert stock.available_quantity == 0
        reservation_count = await db.scalar(
            select(func.count())
            .select_from(InventoryReservation)
            .where(InventoryReservation.tenant_id == tenant_id)
        )
        assert reservation_count == 1


async def test_exchange_cancel_releases_stock_once(test_tenant, test_user):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-EX-3")

    async with TestSessionLocal() as db:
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
            reason="取消换货",
            idempotency_key="ex-cancel",
        )
        await db.commit()

    async with TestSessionLocal() as db:
        exchange = await db.get(Exchange, exchange.id)
        await exchange_service.process_exchange(db, exchange)
        await db.commit()

    # 释放两次：幂等，只回补一次库存
    for _ in range(2):
        async with TestSessionLocal() as db:
            await inventory_service.release(
                db,
                tenant_id=tenant_id,
                business_type="exchange",
                business_id=exchange.id,
                product_id="p-new",
            )
            await db.commit()

    async with TestSessionLocal() as db:
        stock = await inventory_service.get_stock(
            db, tenant_id=tenant_id, product_id="p-new"
        )
        assert stock.available_quantity == 5
        assert stock.reserved_quantity == 0

    # 未预留的换货可以直接取消，不产生额外扣减
    async with TestSessionLocal() as db:
        pending = await exchange_service.create_exchange(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            sku="SKU-OLD",
            target_product_id="p-new",
            target_sku="SKU-NEW",
            quantity=1,
            reason="待取消",
            idempotency_key="ex-cancel-pending",
        )
        await exchange_service.cancel(
            db, pending, code="user_cancelled", message="用户取消"
        )
        await db.commit()
        assert pending.status == ExchangeStatus.CANCELLED


async def test_complaint_create_and_escalation_audit(test_tenant, test_user, test_agent):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-CP-1")

    async with TestSessionLocal() as db:
        complaint = await complaint_service.create_complaint(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            title="物流太慢",
            description="下单一周仍未发货",
            level="low",
            order_id=order.id,
        )

    async with TestSessionLocal() as db:
        complaint = await complaint_service.escalate_complaint(
            db,
            tenant_id=tenant_id,
            complaint_id=complaint.id,
            actor_id=test_agent["id"],
            reason="客户二次投诉且情绪激动",
            new_level="high",
        )
        assert complaint.level == "high"

    async with TestSessionLocal() as db:
        actions = await complaint_service.list_actions(
            db, tenant_id=tenant_id, complaint_id=complaint.id
        )
        assert [action.action_type for action in actions] == ["created", "escalated"]
        escalation = actions[1]
        assert escalation.actor_id == test_agent["id"]
        assert escalation.reason == "客户二次投诉且情绪激动"
        assert escalation.from_level == "low"
        assert escalation.to_level == "high"
        assert len(actions) == 2

    # 等级不能下调
    async with TestSessionLocal() as db:
        with pytest.raises(complaint_service.ComplaintConflict, match="必须高于原等级"):
            await complaint_service.escalate_complaint(
                db,
                tenant_id=tenant_id,
                complaint_id=complaint.id,
                actor_id=test_agent["id"],
                reason="尝试降级",
                new_level="medium",
            )


async def test_complaint_api_requires_update_permission(
    client, test_token, agent_token, test_user
):
    created = await client.post(
        "/api/v1/complaints",
        json={"title": "服务态度", "description": "客服回复不及时", "level": "medium"},
        headers={"Authorization": f"Bearer {test_token}"},
    )
    assert created.status_code == 201, created.text
    complaint_id = created.json()["id"]

    # 客户没有 complaint:update 权限
    denied = await client.post(
        f"/api/v1/complaints/{complaint_id}/escalate",
        json={"reason": "要求升级", "new_level": "high"},
        headers={"Authorization": f"Bearer {test_token}"},
    )
    assert denied.status_code == 403

    escalated = await client.post(
        f"/api/v1/complaints/{complaint_id}/escalate",
        json={"reason": "客户强烈要求", "new_level": "critical"},
        headers={"Authorization": f"Bearer {agent_token}"},
    )
    assert escalated.status_code == 200, escalated.text
    assert escalated.json()["level"] == "critical"


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(after_sales_worker, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(after_sales_worker, "LEASE_OWNER", "test-workflow-worker")


async def test_workflow_worker_recovers_refund_after_crash(
    test_tenant, test_user, monkeypatch
):
    """Worker 崩溃后用数据库状态恢复：UNKNOWN 对账后重新出款成功。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    async with TestSessionLocal() as db:
        order = await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no="SO-WF-1",
            items=[
                {
                    "product_id": "p-1",
                    "sku": "SKU-1",
                    "name": "耳机",
                    "quantity": 1,
                    "unit_price": "60.00",
                }
            ],
        )
        refund = await refund_service.create_refund(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            amount=Decimal("60.00"),
            reason="物流丢件",
            idempotency_key="wf-key-1",
            require_approval=True,
        )
        await refund_service.mark_processing(db, refund)
        key = external_operation_service.stable_idempotency_key(
            "fake-pay", "refund", refund.id
        )
        set_fake_scenario(key, FakeScenario.TIMEOUT_FAIL)
        refund = await refund_service.process_refund(db, refund)
        assert refund.status == "unknown"
        await db.commit()

    # 对账确认未成功且允许重试；供应商恢复后重新执行
    set_fake_scenario(key, FakeScenario.SUCCESS)
    processed = await after_sales_worker.process_workflow_once()
    assert processed >= 1

    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund.id)
        assert refund.status == "succeeded"
        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == refund.id
            )
        )
        assert workflow.status == WorkflowStatus.SUCCEEDED
        assert workflow.current_step == "completed"


async def test_stale_fencing_token_cannot_write_progress(test_tenant, test_user):
    tenant_id, user_id = test_tenant["id"], test_user["id"]

    async with TestSessionLocal() as db:
        order = await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no="SO-WF-2",
            items=[
                {
                    "product_id": "p-1",
                    "sku": "SKU-1",
                    "name": "耳机",
                    "quantity": 1,
                    "unit_price": "10.00",
                }
            ],
        )
        await db.commit()

    async with TestSessionLocal() as db:
        refund = await refund_service.create_refund(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            amount=Decimal("10.00"),
            reason="测试租约",
            idempotency_key="wf-key-2",
        )
        workflow = await workflow_service.get_workflow(
            db, tenant_id, "refund", refund.id
        )
        await db.commit()

    # 第一次认领拿到 token=1
    async with TestSessionLocal() as db:
        claimed = await workflow_service.claim_workflows(
            db, lease_owner="worker-a", lease_seconds=60, limit=10
        )
        target = next(item for item in claimed if item.id == workflow.id)
        stale_token = target.fencing_token
        await db.commit()

    # 重新认领前让旧租约过期，模拟 Worker 崩溃后租约超时
    async with TestSessionLocal() as db:
        workflow = await db.get(AfterSalesWorkflow, workflow.id)
        workflow.lease_expires_at = workflow.created_at
        await db.commit()

    # 重新认领后 token 递增，旧 Worker 的写回必须失败
    async with TestSessionLocal() as db:
        reclaimed = await workflow_service.claim_workflows(
            db, lease_owner="worker-b", lease_seconds=60, limit=10
        )
        assert any(item.id == workflow.id for item in reclaimed)
        await db.commit()

    async with TestSessionLocal() as db:
        result = await workflow_service.advance(
            db,
            workflow.id,
            step="completed",
            status=WorkflowStatus.SUCCEEDED,
            fencing_token=stale_token,
            lease_owner="worker-a",
        )
        assert result is None
        await db.commit()

    async with TestSessionLocal() as db:
        workflow = await db.get(AfterSalesWorkflow, workflow.id)
        assert workflow.status != WorkflowStatus.SUCCEEDED
        assert workflow.lease_owner == "worker-b"
