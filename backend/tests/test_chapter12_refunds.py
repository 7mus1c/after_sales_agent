"""第十二章：退款金额校验、并发、幂等与外部操作 UNKNOWN 对账。"""

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.adapters.payment import FakeScenario, set_fake_scenario
from app.models.agent_run import AgentRun
from app.models.refund import Refund, RefundStatus
from app.models.workflow import AfterSalesWorkflow, WorkflowStep
from app.services import (
    agent_run_service,
    approval_service,
    external_operation_service,
    order_service,
    refund_service,
)
from tests.fixtures.database import TestSessionLocal


async def _order(tenant_id, user_id, *, order_no: str, amount: str = "100.00"):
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


async def _create_refund(tenant_id, user_id, order_id, *, amount="30.00", key=None):
    async with TestSessionLocal() as db:
        return await refund_service.create_refund(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order_id,
            amount=Decimal(amount),
            reason="商品损坏",
            idempotency_key=key or f"k-{uuid.uuid4().hex[:8]}",
            require_approval=True,
        )


async def test_refund_amount_validation(test_tenant, test_user):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-RF-1")

    async with TestSessionLocal() as db:
        with pytest.raises(ValueError, match="超过订单可退金额"):
            await refund_service.create_refund(
                db,
                tenant_id=tenant_id,
                user_id=user_id,
                order_id=order.id,
                amount=Decimal("100.01"),
                reason="超额",
                idempotency_key="k-over",
            )
        with pytest.raises(ValueError, match="必须大于 0"):
            await refund_service.create_refund(
                db,
                tenant_id=tenant_id,
                user_id=user_id,
                order_id=order.id,
                amount=Decimal("0"),
                reason="零元",
                idempotency_key="k-zero",
            )
        with pytest.raises(PermissionError):
            await refund_service.create_refund(
                db,
                tenant_id=tenant_id,
                user_id=uuid.uuid4(),
                order_id=order.id,
                amount=Decimal("1.00"),
                reason="越权",
                idempotency_key="k-other",
            )

    # 取消订单不可退款
    async with TestSessionLocal() as db:
        cancelled = await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no="SO-RF-CANCELLED",
            status="cancelled",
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
        with pytest.raises(ValueError, match="不支持退款"):
            await refund_service.create_refund(
                db,
                tenant_id=tenant_id,
                user_id=user_id,
                order_id=cancelled.id,
                amount=Decimal("1.00"),
                reason="已取消订单",
                idempotency_key="k-cancelled",
            )


async def test_refund_idempotency_and_fingerprint_conflict(test_tenant, test_user):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-RF-2")

    first = await _create_refund(
        tenant_id, user_id, order.id, amount="40.00", key="fixed-key"
    )
    second = await _create_refund(
        tenant_id, user_id, order.id, amount="40.00", key="fixed-key"
    )
    assert first.id == second.id

    async with TestSessionLocal() as db:
        updated = await db.get(type(order), order.id)
        await db.refresh(updated)
        # 幂等重放不会重复累计退款金额
        assert str(updated.refunded_amount) == "40.00"

    with pytest.raises(refund_service.RefundConflict, match="幂等键"):
        await _create_refund(
            tenant_id, user_id, order.id, amount="10.00", key="fixed-key"
        )


async def test_concurrent_refund_never_exceeds_refundable(test_tenant, test_user):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-RF-3", amount="100.00")

    async def attempt(key: str):
        try:
            refund = await _create_refund(
                tenant_id, user_id, order.id, amount="60.00", key=key
            )
            return ("ok", refund.id)
        except ValueError as exc:
            return ("rejected", str(exc))

    results = await asyncio.gather(attempt("concurrent-a"), attempt("concurrent-b"))
    outcomes = sorted(result[0] for result in results)
    # 订单行锁 + CHECK 约束：最多一笔成功，另一笔被拒绝。
    assert outcomes == ["ok", "rejected"]

    async with TestSessionLocal() as db:
        total = await db.scalar(
            select(func.coalesce(func.sum(Refund.amount), 0)).where(
                Refund.order_id == order.id, Refund.status != RefundStatus.CANCELLED
            )
        )
        assert Decimal(str(total)) <= Decimal("100.00")


async def test_refund_unknown_requires_reconciliation(test_tenant, test_user):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-RF-4", amount="50.00")
    refund = await _create_refund(tenant_id, user_id, order.id, amount="50.00")

    async with TestSessionLocal() as db:
        refund = await refund_service.get_refund(
            db, tenant_id=tenant_id, user_id=user_id, refund_id=refund.id
        )
        await refund_service.mark_processing(db, refund)
        key = external_operation_service.stable_idempotency_key(
            "fake-pay", "refund", refund.id
        )
        set_fake_scenario(key, FakeScenario.TIMEOUT_SUCCESS)
        refund = await refund_service.process_refund(db, refund)
        assert refund.status == RefundStatus.UNKNOWN
        operation_id = refund.external_operation_id
        await db.commit()

    # 未对账前再次推进：只能通过对账解决，不能直接重试成失败。
    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund.id)
        refund = await refund_service.process_refund(db, refund)
        assert refund.status == RefundStatus.SUCCEEDED
        await db.commit()

    async with TestSessionLocal() as db:
        from app.models.external_operation import ExternalOperation

        operation = await db.get(ExternalOperation, operation_id)
        assert operation.status == "succeeded"
        assert operation.attempt_count == 1


async def test_refund_snapshot_revalidation_requires_new_approval(
    test_tenant, test_user, test_agent
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-RF-5", amount="80.00")
    refund = await _create_refund(tenant_id, user_id, order.id, amount="20.00")

    async with TestSessionLocal() as db:
        run = await agent_run_service.enqueue_run(
            db, tenant_id, user_id, "申请退款", None
        )
        run_id = run.id
    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 30)
    assert run is not None and run.id == run_id

    async with TestSessionLocal.begin() as db:
        approval = await approval_service.create_pending_approval(
            db,
            tenant_id=tenant_id,
            run_id=run_id,
            attempt=run.attempt,
            tool_call_id="tc-refund",
            tool_name="create_refund_tool",
            title="退款审批",
            description=None,
            payload_snapshot={
                "tool_name": "create_refund_tool",
                "arguments": {},
                "business_snapshot": {
                    "refund_id": str(refund.id),
                    "order_id": str(order.id),
                    "amount": "20.00",
                    "currency": "CNY",
                    "reason": refund.reason,
                    "business_version": refund.version,
                    "order_status": "paid",
                },
            },
            requested_by=user_id,
        )
        approval_id = approval.id

    async with TestSessionLocal() as db:
        await approval_service.approve(
            db, tenant_id=tenant_id, approver_id=test_agent["id"], approval_id=approval_id
        )

    # 审批通过后业务数据被修改（版本号 +1）：旧审批不能继续执行。
    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund.id)
        refund.version += 1
        await db.commit()

    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund.id)
        with pytest.raises(refund_service.RefundConflict, match="必须重新审批"):
            await refund_service.assert_approval_snapshot(
                db,
                refund_id=refund.id,
                snapshot={
                    "refund_id": str(refund.id),
                    "order_id": str(order.id),
                    "amount": "20.00",
                    "currency": "CNY",
                    "reason": refund.reason,
                    "business_version": refund.version - 1,
                    "order_status": "paid",
                },
            )
        await db.commit()

    async with TestSessionLocal() as db:
        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == refund.id
            )
        )
        assert workflow.current_step == WorkflowStep.APPROVAL_STALE
        # 旧审批不会让退款进入出款流程
        assert refund.status == RefundStatus.AWAITING_APPROVAL


async def test_approval_rejection_cancels_refund_and_workflow(
    test_tenant, test_user, test_agent
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-RF-6", amount="70.00")
    refund = await _create_refund(tenant_id, user_id, order.id, amount="70.00")

    async with TestSessionLocal() as db:
        run = await agent_run_service.enqueue_run(
            db, tenant_id, user_id, "申请退款", None
        )
        run_id = run.id
    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 30)

    async with TestSessionLocal.begin() as db:
        approval = await approval_service.create_pending_approval(
            db,
            tenant_id=tenant_id,
            run_id=run_id,
            attempt=run.attempt,
            tool_call_id="tc-refund-reject",
            tool_name="create_refund_tool",
            title="退款审批",
            description=None,
            payload_snapshot={"tool_name": "create_refund_tool", "arguments": {}},
            requested_by=user_id,
        )
        approval_id = approval.id

    async with TestSessionLocal() as db:
        await approval_service.reject(
            db,
            tenant_id=tenant_id,
            approver_id=test_agent["id"],
            approval_id=approval_id,
            reason="不符合退款政策",
        )

    # 审批拒绝后由业务侧取消退款：状态与 Workflow 同步。
    async with TestSessionLocal.begin() as db:
        refund = await db.get(Refund, refund.id)
        await refund_service.cancel(
            db,
            refund,
            code="approval_rejected",
            message="审批未通过，退款已取消",
        )

    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund.id)
        assert refund.status == RefundStatus.CANCELLED
        assert refund.failure_code == "approval_rejected"
        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == refund.id
            )
        )
        assert workflow.status == "cancelled"
        assert workflow.current_step == WorkflowStep.CANCELLED
        order_row = await db.get(type(order), order.id)
        await db.refresh(order_row)
        # 取消后预占额度已退回
        assert str(order_row.refunded_amount) == "0.00"

    async with TestSessionLocal() as db:
        run = await db.get(AgentRun, run_id)
        # 审批拒绝不等于 Run 失败/完成：Run 状态由 Run 自己的状态机维护。
        assert run.status in ("queued", "running", "waiting_approval")
