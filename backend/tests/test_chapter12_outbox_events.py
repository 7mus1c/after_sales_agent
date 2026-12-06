"""第十二章：Outbox 事务一致性、重复投递、RunEvent 逻辑事件唯一性。"""

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.adapters.payment import FakeScenario, set_fake_scenario
from app.models.external_operation import ExternalOperation, OutboxEvent
from app.models.refund import Refund
from app.models.run_event import RunEvent, RunEventType
from app.services import (
    agent_run_service,
    external_operation_service,
    order_service,
    outbox_service,
    refund_service,
    run_event_service,
)
from app.workers import outbox as outbox_worker
from tests.fixtures.database import TestSessionLocal


async def _order(tenant_id, user_id, order_no="SO-OB-1"):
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
                    "unit_price": "30.00",
                }
            ],
        )


async def _run(tenant_id, user_id):
    async with TestSessionLocal() as db:
        run = await agent_run_service.enqueue_run(
            db, tenant_id, user_id, "售后测试", None
        )
        run_id = run.id
    # RunEvent 只允许写入正在执行的 Run：先领取让 Run 进入 running。
    async with TestSessionLocal.begin() as db:
        claimed = await agent_run_service.claim_next_run(db, 30)
    assert claimed is not None and claimed.id == run_id
    return run_id


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(outbox_worker, "AsyncSessionLocal", TestSessionLocal)


async def test_outbox_absent_when_business_transaction_rolls_back(
    test_tenant, test_user
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id)

    async with TestSessionLocal() as db:
        await refund_service.create_refund(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            amount=Decimal("10.00"),
            reason="回滚测试",
            idempotency_key="rollback-key",
            commit=False,
        )
        await db.rollback()

    async with TestSessionLocal() as db:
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
                .select_from(Refund)
                .where(Refund.tenant_id == tenant_id)
            )
        ) == 0
        fresh_order = await db.get(type(order), order.id)
        await db.refresh(fresh_order)
        assert str(fresh_order.refunded_amount) == "0.00"


async def test_outbox_is_delivered_after_worker_crash(test_tenant, test_user):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-OB-2")

    # 业务提交后 Worker 崩溃：Outbox 仍是 pending，可被下一次扫描认领
    async with TestSessionLocal() as db:
        await refund_service.create_refund(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            amount=Decimal("5.00"),
            reason="崩溃测试",
            idempotency_key="crash-key",
        )

    delivered = await outbox_worker.process_outbox_once()
    assert delivered >= 1

    async with TestSessionLocal() as db:
        pending = await outbox_service.count_pending(db, tenant_id)
        assert pending == 0
        event = await db.scalar(
            select(OutboxEvent).where(OutboxEvent.tenant_id == tenant_id)
        )
        assert event.status == "published"
        assert event.published_at is not None


async def test_duplicate_delivery_creates_single_logical_run_event(
    test_tenant, test_user
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    run_id = await _run(tenant_id, user_id)

    payload = {
        "target": "run_event",
        "run_id": str(run_id),
        "event_type": "status_changed",
        "attempt": 1,
        "status": "running",
    }
    async with TestSessionLocal() as db:
        event = await outbox_service.enqueue(
            db,
            tenant_id=tenant_id,
            aggregate_type="refund",
            aggregate_id=uuid.uuid4(),
            event_type="refund.succeeded",
            logical_key=f"refund:dup:{run_id}",
            payload=payload,
        )
        event_id = event.id
        await db.commit()

    # 模拟重复投递：连续投递两次
    for _ in range(2):
        async with TestSessionLocal() as db:
            event = await outbox_service.get_for_update(db, event_id)
            await outbox_service.publish_event(db, event)
            await db.commit()

    async with TestSessionLocal() as db:
        events = (
            await db.scalars(
                select(RunEvent).where(
                    RunEvent.run_id == run_id,
                    RunEvent.logical_event_key == f"refund:dup:{run_id}",
                )
            )
        ).all()
        assert len(events) == 1
        assert events[0].status == "running"
        # 逻辑事件已投递，重复处理不会改回 pending
        event = await db.get(OutboxEvent, event_id)
        assert event.status == "published"


async def test_run_event_logical_key_dedup_and_seq_order(test_tenant, test_user):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    run_id = await _run(tenant_id, user_id)

    async with TestSessionLocal() as db:
        first = await run_event_service.record_logical_event(
            db,
            run_id,
            event_type=RunEventType.STATUS_CHANGED,
            attempt=1,
            logical_event_key="evt-1",
            status="running",
        )
        duplicate = await run_event_service.record_logical_event(
            db,
            run_id,
            event_type=RunEventType.STATUS_CHANGED,
            attempt=1,
            logical_event_key="evt-1",
            status="failed",
        )
        second = await run_event_service.record_logical_event(
            db,
            run_id,
            event_type=RunEventType.STATUS_CHANGED,
            attempt=1,
            logical_event_key="evt-2",
            status="completed",
        )
        await db.commit()

    assert first is not None
    assert duplicate is None
    assert second is not None and second.seq == first.seq + 1

    async with TestSessionLocal() as db:
        after_first = await run_event_service.list_run_events(
            db, run_id, after_seq=first.seq
        )
        assert [event.seq for event in after_first] == [second.seq]
        all_events = await run_event_service.list_run_events(db, run_id)
        assert all_events[-2].status == "running"
        assert all_events[-1].status == "completed"


async def test_concurrent_logical_events_keep_seq_order(test_tenant, test_user):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    run_id = await _run(tenant_id, user_id)

    async def emit(key: str):
        async with TestSessionLocal() as db:
            event = await run_event_service.record_logical_event(
                db,
                run_id,
                event_type=RunEventType.STATUS_CHANGED,
                attempt=1,
                logical_event_key=key,
                status="running",
            )
            await db.commit()
            return event.seq if event else None

    async with TestSessionLocal() as db:
        baseline = await db.scalar(
            select(func.max(RunEvent.seq)).where(RunEvent.run_id == run_id)
        )
    seqs = await asyncio.gather(emit("c-1"), emit("c-2"), emit("c-3"))
    # 并发写入由 Run 行锁串行化：seq 连续且不重复
    assert sorted(seqs) == [baseline + 1, baseline + 2, baseline + 3]

    async with TestSessionLocal() as db:
        events = await run_event_service.list_run_events(
            db, run_id, after_seq=baseline
        )
        assert [event.seq for event in events] == [
            baseline + 1,
            baseline + 2,
            baseline + 3,
        ]


async def test_external_operation_stable_key_and_retry_rules(
    test_tenant, test_user
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-OB-3")

    async with TestSessionLocal() as db:
        refund = await refund_service.create_refund(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order.id,
            amount=Decimal("8.00"),
            reason="外部操作",
            idempotency_key="ext-key",
        )
        await db.commit()

    key = external_operation_service.stable_idempotency_key(
        "fake-pay", "refund", refund.id
    )

    async with TestSessionLocal() as db:
        first, created_first = await external_operation_service.get_or_create(
            db,
            tenant_id=tenant_id,
            provider="fake-pay",
            operation_type="refund",
            business_type="refund",
            business_id=refund.id,
            idempotency_key=key,
            request_snapshot={"amount": "8.00"},
        )
        second, created_second = await external_operation_service.get_or_create(
            db,
            tenant_id=tenant_id,
            provider="fake-pay",
            operation_type="refund",
            business_type="refund",
            business_id=refund.id,
            idempotency_key=key,
            request_snapshot={"amount": "8.00"},
        )
        await db.commit()
        assert created_first is True
        assert created_second is False
        assert first.id == second.id

    # 明确失败：不会自动重试
    set_fake_scenario(key, FakeScenario.DECLINE)
    async with TestSessionLocal() as db:
        operation = await db.get(ExternalOperation, first.id)
        operation = await external_operation_service.execute(
            db,
            operation,
            amount=Decimal("8.00"),
            currency="CNY",
        )
        assert operation.status == "failed"
        attempts = operation.attempt_count
        again = await external_operation_service.execute(
            db,
            operation,
            amount=Decimal("8.00"),
            currency="CNY",
        )
        assert again.attempt_count == attempts
        await db.commit()

    # 查询不可用：UNKNOWN 保持，不允许当作失败重试
    async with TestSessionLocal() as db:
        unknown = ExternalOperation(
            tenant_id=tenant_id,
            provider="fake-pay",
            operation_type="refund",
            business_type="refund",
            business_id=uuid.uuid4(),
            provider_idempotency_key=f"unknown-{uuid.uuid4().hex[:8]}",
            request_snapshot={"amount": "1.00"},
        )
        db.add(unknown)
        await db.flush()
        set_fake_scenario(unknown.provider_idempotency_key, FakeScenario.QUERY_UNAVAILABLE)
        unknown.status = "unknown"
        await db.flush()
        reconciled = await external_operation_service.reconcile(db, unknown)
        assert reconciled.status == "unknown"
        assert "对账暂不可用" in reconciled.last_error
        await db.commit()

    # 超时场景抛 ProviderTimeout，Service 落 UNKNOWN
    async with TestSessionLocal() as db:
        operation = await db.get(ExternalOperation, first.id)
        operation.status = "pending"
        await db.flush()
        set_fake_scenario(key, FakeScenario.TIMEOUT_SUCCESS)
        operation = await external_operation_service.execute(
            db,
            operation,
            amount=Decimal("8.00"),
            currency="CNY",
        )
        assert operation.status == "unknown"
        await db.commit()

    # 对账确认供应商实际已成功 → succeeded，不重复出款
    async with TestSessionLocal() as db:
        operation = await db.get(ExternalOperation, first.id)
        operation = await external_operation_service.reconcile(db, operation)
        assert operation.status == "succeeded"
        await db.commit()
