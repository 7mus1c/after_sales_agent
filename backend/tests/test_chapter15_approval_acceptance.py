"""第十五章：人工审批与前端审批页全链路验收。

全部使用真实 PostgreSQL、真实 Graph、真实 Worker 恢复入口与真实审批 API，
断言数据库最终状态、事件序列与外部副作用次数，而不是只看 HTTP 200。

覆盖现有测试没有覆盖的部分：
1. 批准后恢复使用原 thread / attempt，事件序列完整，重复执行恢复任务幂等；
2. 撤销撤销恢复任务、递增 execution_token、旧 Worker 业务写入被拒绝；
3. 已决策审批不能再撤销，重复撤销不重复写事件；
4. 审批参数快照不接受客户端篡改；
5. 业务审批（不依赖 Agent Run）超时后取消退款并收尾 Workflow；
6. 审批 API 返回契约与前端 ApprovalResponse 字段一致。
"""

import asyncio
from decimal import Decimal
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import func, select, text

from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.exchange import Exchange, ExchangeStatus
from app.models.inventory import InventoryReservation
from app.models.recovery_task import (
    RecoveryTask,
    RecoveryTaskKind,
    RecoveryTaskStatus,
)
from app.models.refund import Refund, RefundStatus
from app.models.run_event import RunEvent, RunEventType
from app.models.tool_execution import ToolExecution
from app.models.workflow import AfterSalesWorkflow, WorkflowStatus
from app.services import (
    agent_run_service,
    approval_service,
    inventory_service,
    order_service,
    recovery_task_service,
)
from app.services.run_event_service import list_run_events
from app.services.tool_execution_service import StaleExecutionLease, execute_once
from app.workers import after_sales as after_sales_worker
from app.workers import agent_runs

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"
APPROVALS_URL = "/api/v1/agent/approvals"
REFUNDS_URL = "/api/v1/refunds"
EXCHANGES_URL = "/api/v1/exchanges"
LEASE_OWNER = "chapter15-approval-worker"

# 前端 src/features/agent/api.ts 中的 ApprovalResponse 字段集合：
# 后端响应必须与之完全一致，多一个少一个都视为契约破坏。
FRONTEND_APPROVAL_KEYS = {
    "approval_id",
    "run_id",
    "attempt",
    "tool_call_id",
    "tool_name",
    "business_type",
    "business_id",
    "status",
    "approval_type",
    "title",
    "description",
    "payload_snapshot",
    "requested_by",
    "decided_by",
    "decision",
    "rejection_reason",
    "expires_at",
    "decided_at",
    "created_at",
    "updated_at",
}


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(agent_runs, "LEASE_OWNER", LEASE_OWNER)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _refund_call(order_id, tool_call_id="tc-ch15-refund", amount="30.00"):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": tool_call_id,
                "name": "create_refund_tool",
                "args": {
                    "order_id": str(order_id),
                    "amount": amount,
                    "reason": "商品损坏",
                },
            }
        ],
    )


async def _order(tenant_id, user_id, order_no="SO-CH15-1"):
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
                    "unit_price": "100.00",
                }
            ],
        )


async def _pause_refund_run(client, token, checkpointer, order_id):
    """真实链路：提交 Run → 领取 → Graph 执行到高风险工具 → interrupt。"""

    response = await client.post(
        RUNS_URL, json={"message": "我要退款"}, headers=_auth(token)
    )
    assert response.status_code == 202, response.text
    run_id = UUID(response.json()["run_id"])

    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 30)
    assert run is not None and run.id == run_id

    graph = build_ticket_agent_graph(
        FakeChatModel([_refund_call(order_id)]), checkpointer=checkpointer
    )
    await agent_runs.execute_run(graph, run, 30)

    async with TestSessionLocal() as db:
        pending = await db.get(AgentRun, run_id)
        assert pending.status == AgentRunStatus.WAITING_APPROVAL
    return run_id


async def _approval_of(run_id) -> Approval:
    async with TestSessionLocal() as db:
        approval = await db.scalar(select(Approval).where(Approval.run_id == run_id))
    assert approval is not None
    return approval


async def _claim_recovery():
    async with TestSessionLocal.begin() as db:
        task = await recovery_task_service.claim_next_task(
            db, lease_owner=LEASE_OWNER, lease_seconds=60
        )
    assert task is not None
    return task


async def _run_row(run_id) -> AgentRun:
    async with TestSessionLocal() as db:
        run = await db.get(AgentRun, run_id)
    assert run is not None
    return run


async def _events(run_id) -> list[RunEvent]:
    async with TestSessionLocal() as db:
        return await list_run_events(db, run_id)


def _status_sequence(events: list[RunEvent]) -> list[str]:
    return [
        event.status
        for event in events
        if event.event_type == RunEventType.STATUS_CHANGED
    ]


# ---------------------------------------------------------------------------
# 4.1 退款批准：原 thread / attempt、事件序列、重复恢复幂等
# ---------------------------------------------------------------------------


async def test_approved_refund_resumes_original_thread_and_is_idempotent(
    client, test_token, agent_token, test_user, postgres_checkpointer
):
    order = await _order(test_user["tenant_id"], test_user["id"])
    run_id = await _pause_refund_run(
        client, test_token, postgres_checkpointer, order.id
    )
    approval = await _approval_of(run_id)
    assert approval.status == ApprovalStatus.PENDING
    assert approval.attempt == 1
    original = await _run_row(run_id)

    response = await client.post(
        f"{APPROVALS_URL}/{approval.id}/approve", headers=_auth(agent_token)
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"

    # 批准只落审批与恢复任务，Run 仍等待恢复执行。
    async with TestSessionLocal() as db:
        tasks = list(
            (
                await db.scalars(
                    select(RecoveryTask).where(RecoveryTask.approval_id == approval.id)
                )
            ).all()
        )
    assert len(tasks) == 1
    assert tasks[0].kind == RecoveryTaskKind.APPROVAL
    assert (await _run_row(run_id)).status == AgentRunStatus.WAITING_APPROVAL

    task = await _claim_recovery()
    assert task.approval_id == approval.id
    graph = build_ticket_agent_graph(
        FakeChatModel([AIMessage(content="退款已提交")]),
        checkpointer=postgres_checkpointer,
    )
    await agent_runs.recover_task(graph, task, 30)

    completed = await _run_row(run_id)
    assert completed.status == AgentRunStatus.COMPLETED
    # 恢复必须沿用原 Run 的 attempt 与 Checkpoint 线程，不能另起线程。
    assert completed.attempt == original.attempt
    assert completed.thread_id == original.thread_id
    expected_thread = agent_run_service.langgraph_thread_id(completed)

    async with TestSessionLocal() as db:
        refund = await db.scalar(
            select(Refund).where(
                Refund.order_id == order.id, Refund.tenant_id == order.tenant_id
            )
        )
        assert refund is not None
        assert refund.status == RefundStatus.SUCCEEDED
        assert refund.approval_id == approval.id
        assert refund.amount == Decimal("30.00")

        executions = await db.scalar(
            select(func.count())
            .select_from(ToolExecution)
            .where(ToolExecution.run_id == run_id)
        )
        assert executions == 1

        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == refund.id
            )
        )
        assert workflow.status == WorkflowStatus.SUCCEEDED
        # Checkpoint 只存在于这一个派生线程上，没有通过新 thread_id 绕过。
        threads = (
            await db.execute(
                text(
                    "select distinct thread_id from checkpoints "
                    "where thread_id like :prefix order by thread_id"
                ),
                {"prefix": f"{completed.thread_id}%"},
            )
        ).scalars().all()
        assert threads == [expected_thread]

    events = await _events(run_id)
    statuses = _status_sequence(events)
    assert statuses[0] == AgentRunStatus.QUEUED
    assert statuses[1] == AgentRunStatus.RUNNING
    assert statuses[-1] == AgentRunStatus.COMPLETED
    assert [e.event_type for e in events].count(RunEventType.APPROVAL_REQUESTED) == 1
    assert [e.event_type for e in events].count(RunEventType.APPROVAL_RESOLVED) == 1
    assert RunEventType.APPROVAL_CANCELLED not in {e.event_type for e in events}
    assert RunEventType.APPROVAL_EXPIRED not in {e.event_type for e in events}

    # 重复执行同一条恢复任务：不再调用模型、不再产生副作用、不再追加事件。
    event_count = len(events)
    replay_graph = build_ticket_agent_graph(
        FakeChatModel([]), checkpointer=postgres_checkpointer
    )
    await agent_runs.recover_task(replay_graph, task, 30)

    assert (await _run_row(run_id)).status == AgentRunStatus.COMPLETED
    assert len(await _events(run_id)) == event_count
    async with TestSessionLocal() as db:
        refunds = await db.scalar(
            select(func.count())
            .select_from(Refund)
            .where(Refund.order_id == order.id)
        )
        assert refunds == 1
        executions = await db.scalar(
            select(func.count())
            .select_from(ToolExecution)
            .where(ToolExecution.run_id == run_id)
        )
        assert executions == 1
    assert expected_thread == agent_run_service.langgraph_thread_id(completed)


# ---------------------------------------------------------------------------
# 4.3 撤销：恢复任务取消、execution_token 失效、旧 Worker 不能继续执行
# ---------------------------------------------------------------------------


async def test_cancel_approval_cancels_recovery_task_and_revokes_fencing(
    client, test_token, agent_token, test_user, postgres_checkpointer
):
    order = await _order(
        test_user["tenant_id"], test_user["id"], order_no="SO-CH15-CANCEL"
    )
    run_id = await _pause_refund_run(
        client, test_token, postgres_checkpointer, order.id
    )
    approval = await _approval_of(run_id)

    # 模拟 Worker 崩溃后的崩溃恢复任务：Run 退回 RUNNING 并超时。
    async with TestSessionLocal.begin() as db:
        await db.execute(
            AgentRun.__table__.update()
            .where(AgentRun.id == run_id)
            .values(
                status=AgentRunStatus.RUNNING,
                deadline_at=func.clock_timestamp()
                - func.make_interval(0, 0, 0, 0, 0, 0, 1),
            )
        )
        await agent_run_service.expire_runs(db)

    async with TestSessionLocal() as db:
        crash_tasks = list(
            (
                await db.scalars(
                    select(RecoveryTask).where(RecoveryTask.run_id == run_id)
                )
            ).all()
        )
        run = await db.get(AgentRun, run_id)
    assert run.status == AgentRunStatus.RECOVERING
    assert len(crash_tasks) == 1
    assert crash_tasks[0].kind == RecoveryTaskKind.CRASH
    token_before_cancel = run.execution_token

    response = await client.post(
        f"{APPROVALS_URL}/{approval.id}/cancel", headers=_auth(agent_token)
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"

    async with TestSessionLocal() as db:
        cancelled = await db.get(Approval, approval.id)
        run = await db.get(AgentRun, run_id)
        task_status = await db.scalar(
            select(RecoveryTask.status).where(RecoveryTask.run_id == run_id)
        )
    assert cancelled.status == ApprovalStatus.CANCELLED
    assert run.status == AgentRunStatus.CANCELLED
    # 撤销必须递增执行权令牌，让撤销前启动的 Worker 立即失效。
    assert run.execution_token == token_before_cancel + 1
    assert task_status == RecoveryTaskStatus.CANCELLED

    # 已取消的任务不能再被领取执行。
    async with TestSessionLocal.begin() as db:
        assert (
            await recovery_task_service.claim_next_task(
                db, lease_owner=LEASE_OWNER, lease_seconds=60
            )
            is None
        )

    # 旧 Worker 的业务写入仍然被 execution_token 拒绝。
    async with TestSessionLocal() as db:
        with pytest.raises(StaleExecutionLease):
            await execute_once(
                db,
                tenant_id=test_user["tenant_id"],
                run_id=run_id,
                attempt=1,
                tool_call_id="tc-ch15-stale-write",
                tool_name="create_refund_tool",
                arguments={},
                action=lambda db, args, commit: None,
                execution_fence=(run_id, 1, token_before_cancel),
            )
        await db.rollback()

    # 重复撤销：状态不变，approval_cancelled 事件只写一次。
    again = await client.post(
        f"{APPROVALS_URL}/{approval.id}/cancel", headers=_auth(agent_token)
    )
    assert again.status_code == 200
    assert again.json()["status"] == "cancelled"

    events = await _events(run_id)
    cancelled_events = [
        e for e in events if e.event_type == RunEventType.APPROVAL_CANCELLED
    ]
    assert len(cancelled_events) == 1
    # 撤销后不得再把 Run 写回任何成功状态；审批前创建的退款草稿必须取消，
    # 且没有真正出款。
    assert (await _run_row(run_id)).status == AgentRunStatus.CANCELLED
    async with TestSessionLocal() as db:
        refund = await db.scalar(
            select(Refund).where(
                Refund.order_id == order.id, Refund.tenant_id == order.tenant_id
            )
        )
        assert refund is not None
        assert refund.status == RefundStatus.CANCELLED


# ---------------------------------------------------------------------------
# 已决策的审批不能被撤销
# ---------------------------------------------------------------------------


async def test_decided_approval_cannot_be_cancelled(
    client, test_token, agent_token, test_user, postgres_checkpointer
):
    order = await _order(
        test_user["tenant_id"], test_user["id"], order_no="SO-CH15-DECIDED"
    )
    run_id = await _pause_refund_run(
        client, test_token, postgres_checkpointer, order.id
    )
    approval = await _approval_of(run_id)

    approved = await client.post(
        f"{APPROVALS_URL}/{approval.id}/approve", headers=_auth(agent_token)
    )
    assert approved.status_code == 200

    rejected_cancel = await client.post(
        f"{APPROVALS_URL}/{approval.id}/cancel", headers=_auth(agent_token)
    )
    assert rejected_cancel.status_code == 409

    async with TestSessionLocal() as db:
        row = await db.get(Approval, approval.id)
        run = await db.get(AgentRun, run_id)
    assert row.status == ApprovalStatus.APPROVED
    assert row.decision == "approved"
    assert row.decided_by is not None
    assert run.status == AgentRunStatus.WAITING_APPROVAL
    events = await _events(run_id)
    assert RunEventType.APPROVAL_CANCELLED not in {e.event_type for e in events}


# ---------------------------------------------------------------------------
# 审批参数快照不接受客户端篡改
# ---------------------------------------------------------------------------


async def test_approval_snapshot_rejects_client_tampering(
    client, test_token, agent_token, test_user, postgres_checkpointer
):
    order = await _order(
        test_user["tenant_id"], test_user["id"], order_no="SO-CH15-TAMPER"
    )
    run_id = await _pause_refund_run(
        client, test_token, postgres_checkpointer, order.id
    )
    approval = await _approval_of(run_id)
    original_snapshot = approval.payload_snapshot
    assert original_snapshot["arguments"]["amount"] == "30.00"

    tampered = await client.post(
        f"{APPROVALS_URL}/{approval.id}/approve",
        headers=_auth(agent_token),
        json={
            "payload_snapshot": {
                "arguments": {"order_id": str(order.id), "amount": "999999.00"}
            },
            "amount": "999999.00",
        },
    )
    assert tampered.status_code == 200
    assert tampered.json()["payload_snapshot"] == original_snapshot

    async with TestSessionLocal() as db:
        stored = await db.get(Approval, approval.id)
        assert stored.payload_snapshot == original_snapshot

    task = await _claim_recovery()
    graph = build_ticket_agent_graph(
        FakeChatModel([AIMessage(content="已按快照金额退款")]),
        checkpointer=postgres_checkpointer,
    )
    await agent_runs.recover_task(graph, task, 30)

    async with TestSessionLocal() as db:
        refund = await db.scalar(
            select(Refund).where(
                Refund.order_id == order.id, Refund.tenant_id == order.tenant_id
            )
        )
        assert refund.status == RefundStatus.SUCCEEDED
        # 实际执行金额来自审批快照，客户端篡改的金额没有生效。
        assert refund.amount == Decimal("30.00")


# ---------------------------------------------------------------------------
# 4.4 业务审批超时：不依赖 Agent Run，也要收尾业务单据
# ---------------------------------------------------------------------------


async def test_business_refund_approval_expiry_cancels_document_without_agent_run(
    client, test_token, test_user
):
    order = await _order(
        test_user["tenant_id"], test_user["id"], order_no="SO-CH15-EXPIRE"
    )
    response = await client.post(
        REFUNDS_URL,
        json={
            "order_id": str(order.id),
            "amount": "20.00",
            "reason": "超时退款",
        },
        headers=_auth(test_token),
    )
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "awaiting_approval"
    refund_id = UUID(response.json()["id"])

    async with TestSessionLocal() as db:
        approval = await db.scalar(
            select(Approval).where(
                Approval.business_type == "refund",
                Approval.business_id == refund_id,
                Approval.status == ApprovalStatus.PENDING,
            )
        )
    assert approval is not None
    # 业务审批不依赖 Agent Run。
    assert approval.run_id is None
    assert approval.approval_type == "business"

    async with TestSessionLocal.begin() as db:
        await db.execute(
            Approval.__table__.update()
            .where(Approval.id == approval.id)
            .values(expires_at=func.clock_timestamp() - func.make_interval(0, 0, 0, 0, 0, 0, 1))
        )

    async with TestSessionLocal.begin() as db:
        assert await approval_service.expire_approvals(db) >= 1

    async with TestSessionLocal() as db:
        expired = await db.get(Approval, approval.id)
        refund = await db.get(Refund, refund_id)
        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == refund_id
            )
        )
        task_count = await db.scalar(
            select(func.count())
            .select_from(RecoveryTask)
            .where(RecoveryTask.approval_id == approval.id)
        )
        run_count = await db.scalar(
            select(func.count())
            .select_from(AgentRun)
            .where(AgentRun.tenant_id == test_user["tenant_id"])
        )
    assert expired.status == ApprovalStatus.EXPIRED
    assert expired.decision == "expired"
    assert refund.status == RefundStatus.CANCELLED
    assert workflow.status == WorkflowStatus.CANCELLED
    # 业务审批超时不会创建恢复任务，也不应该凭空产生 Agent Run。
    assert task_count == 0
    assert run_count == 0

    # 重复扫描不重复流转、不抛错。
    async with TestSessionLocal.begin() as db:
        await approval_service.expire_approvals(db)
    async with TestSessionLocal() as db:
        assert (await db.get(Approval, approval.id)).status == ApprovalStatus.EXPIRED
        assert (await db.get(Refund, refund_id)).status == RefundStatus.CANCELLED


# ---------------------------------------------------------------------------
# 换货业务审批被拒绝：取消单据且不产生库存预占
# ---------------------------------------------------------------------------


async def test_business_exchange_approval_rejection_releases_nothing(
    client, test_token, agent_token, test_user, monkeypatch
):
    monkeypatch.setattr(after_sales_worker, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(after_sales_worker, "LEASE_OWNER", "ch15-after-sales")

    tenant_id, user_id = test_user["tenant_id"], test_user["id"]
    async with TestSessionLocal() as db:
        order = await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no="SO-CH15-EXC-REJECT",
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
            "reason": "将被拒绝的换货",
        },
        headers=_auth(test_token),
    )
    assert response.status_code == 201, response.text
    exchange_id = UUID(response.json()["id"])
    assert response.json()["status"] == "awaiting_approval"

    async with TestSessionLocal() as db:
        approval = await db.scalar(
            select(Approval).where(
                Approval.business_type == "exchange",
                Approval.business_id == exchange_id,
            )
        )
    assert approval is not None
    assert approval.run_id is None

    rejected = await client.post(
        f"{APPROVALS_URL}/{approval.id}/reject",
        headers=_auth(agent_token),
        json={"reason": "库存不足，不予换货"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"

    # 售后 Worker 之后即使扫描到该 Workflow，也不能越过已拒绝的审批。
    await after_sales_worker.process_workflow_once()

    async with TestSessionLocal() as db:
        exchange = await db.get(Exchange, exchange_id)
        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == exchange_id
            )
        )
        stock = await inventory_service.get_stock(
            db, tenant_id=tenant_id, product_id="p-new"
        )
        reservations = await db.scalar(
            select(func.count())
            .select_from(InventoryReservation)
            .where(InventoryReservation.business_id == exchange_id)
        )
    assert exchange.status == ExchangeStatus.CANCELLED
    assert workflow.status == WorkflowStatus.CANCELLED
    # 审批前不预占，拒绝后也不应该凭空出现预占或库存扣减。
    assert reservations == 0
    assert stock.available_quantity == 2


# ---------------------------------------------------------------------------
# 前端契约：真实 API 响应字段与 ApprovalResponse 完全一致
# ---------------------------------------------------------------------------

async def test_approval_api_contract_matches_frontend_type(
    client, test_token, agent_token, test_user, postgres_checkpointer
):
    order = await _order(
        test_user["tenant_id"], test_user["id"], order_no="SO-CH15-CONTRACT"
    )
    run_id = await _pause_refund_run(
        client, test_token, postgres_checkpointer, order.id
    )
    approval = await _approval_of(run_id)

    detail = await client.get(
        f"{APPROVALS_URL}/{approval.id}", headers=_auth(agent_token)
    )
    assert detail.status_code == 200
    body = detail.json()
    assert set(body) == FRONTEND_APPROVAL_KEYS
    assert body["approval_id"] == str(approval.id)
    assert body["run_id"] == str(run_id)
    assert body["attempt"] == 1
    assert body["approval_type"] == "tool_call"
    assert body["requested_by"] == str(test_user["id"])

    listing = await client.get(
        f"{APPROVALS_URL}?status=pending&page=1&page_size=10",
        headers=_auth(agent_token),
    )
    assert listing.status_code == 200
    rows = listing.json()
    assert len(rows) == 1
    assert set(rows[0]) == FRONTEND_APPROVAL_KEYS

    # 业务审批复用同一响应结构，业务字段为空、业务关联字段有值。
    refund_response = await client.post(
        REFUNDS_URL,
        json={
            "order_id": str(order.id),
            "amount": "10.00",
            "reason": "契约测试",
        },
        headers=_auth(test_token),
    )
    assert refund_response.status_code == 201
    refund_id = refund_response.json()["id"]
    async with TestSessionLocal() as db:
        business = await db.scalar(
            select(Approval).where(
                Approval.business_type == "refund",
                Approval.business_id == UUID(refund_id),
            )
        )
    business_detail = await client.get(
        f"{APPROVALS_URL}/{business.id}", headers=_auth(agent_token)
    )
    assert business_detail.status_code == 200
    business_body = business_detail.json()
    assert set(business_body) == FRONTEND_APPROVAL_KEYS
    assert business_body["run_id"] is None
    assert business_body["attempt"] is None
    assert business_body["approval_type"] == "business"
    assert business_body["business_type"] == "refund"
    assert business_body["business_id"] == refund_id


# ---------------------------------------------------------------------------
# 重复决策与并发保护：批准后拒绝、撤销后批准都返回 409
# ---------------------------------------------------------------------------


async def test_conflicting_decisions_after_approval_are_rejected(
    client, test_token, agent_token, test_user, postgres_checkpointer
):
    order = await _order(
        test_user["tenant_id"], test_user["id"], order_no="SO-CH15-CONFLICT"
    )
    run_id = await _pause_refund_run(
        client, test_token, postgres_checkpointer, order.id
    )
    approval = await _approval_of(run_id)

    first = await client.post(
        f"{APPROVALS_URL}/{approval.id}/approve", headers=_auth(agent_token)
    )
    assert first.status_code == 200

    second = await client.post(
        f"{APPROVALS_URL}/{approval.id}/reject",
        headers=_auth(agent_token),
        json={"reason": "迟到的拒绝"},
    )
    assert second.status_code == 409

    async with TestSessionLocal() as db:
        row = await db.get(Approval, approval.id)
    assert row.status == ApprovalStatus.APPROVED
    assert row.decision == "approved"

    events = await _events(run_id)
    assert [e.event_type for e in events].count(RunEventType.APPROVAL_RESOLVED) == 1

    # 并发批准（同一审批两次）也只能有一个终态、一条事件。
    concurrent = await asyncio.gather(
        client.post(
            f"{APPROVALS_URL}/{approval.id}/approve", headers=_auth(agent_token)
        ),
        client.post(
            f"{APPROVALS_URL}/{approval.id}/approve", headers=_auth(agent_token)
        ),
    )
    assert {response.status_code for response in concurrent} == {200}
    events = await _events(run_id)
    assert [e.event_type for e in events].count(RunEventType.APPROVAL_RESOLVED) == 1


# ---------------------------------------------------------------------------
# 4.5 撤销与恢复任务领取并发：任意顺序都必须收敛到“已取消”
# ---------------------------------------------------------------------------


async def test_cancel_concurrent_with_recovery_claim_stays_consistent(
    client, test_token, agent_token, test_user, postgres_checkpointer
):
    order = await _order(
        test_user["tenant_id"], test_user["id"], order_no="SO-CH15-RACE"
    )
    run_id = await _pause_refund_run(
        client, test_token, postgres_checkpointer, order.id
    )
    approval = await _approval_of(run_id)

    # 制造一条可被领取的崩溃恢复任务。
    async with TestSessionLocal.begin() as db:
        await db.execute(
            AgentRun.__table__.update()
            .where(AgentRun.id == run_id)
            .values(
                status=AgentRunStatus.RUNNING,
                deadline_at=func.clock_timestamp()
                - func.make_interval(0, 0, 0, 0, 0, 0, 1),
            )
        )
        await agent_run_service.expire_runs(db)

    async def claim():
        async with TestSessionLocal.begin() as db:
            return await recovery_task_service.claim_next_task(
                db, lease_owner=LEASE_OWNER, lease_seconds=60
            )

    claimed, cancel_response = await asyncio.gather(
        claim(),
        client.post(
            f"{APPROVALS_URL}/{approval.id}/cancel", headers=_auth(agent_token)
        ),
    )
    assert cancel_response.status_code == 200

    async with TestSessionLocal() as db:
        row = await db.get(Approval, approval.id)
        run = await db.get(AgentRun, run_id)
        tasks = list(
            (
                await db.scalars(
                    select(RecoveryTask).where(RecoveryTask.run_id == run_id)
                )
            ).all()
        )
        refund = await db.scalar(
            select(Refund).where(
                Refund.order_id == order.id, Refund.tenant_id == order.tenant_id
            )
        )
    assert row.status == ApprovalStatus.CANCELLED
    assert run.status == AgentRunStatus.CANCELLED
    # 无论领取与撤销谁先提交，所有恢复任务最终都必须被取消。
    assert tasks and all(
        task.status == RecoveryTaskStatus.CANCELLED for task in tasks
    )
    assert refund.status == RefundStatus.CANCELLED

    # 即使撤销前已经领取到任务，旧 Worker 也不能继续执行任何副作用。
    if claimed is not None:
        model = FakeChatModel([])
        graph = build_ticket_agent_graph(
            model, checkpointer=postgres_checkpointer
        )
        await agent_runs.recover_task(graph, claimed, 30)
        assert model.invocation_count == 0
        assert (await _run_row(run_id)).status == AgentRunStatus.CANCELLED
        async with TestSessionLocal() as db:
            executions = await db.scalar(
                select(func.count())
                .select_from(ToolExecution)
                .where(ToolExecution.run_id == run_id)
            )
            assert executions == 0


# ---------------------------------------------------------------------------
# 审批恢复过程中再次进入 interrupt：只执行已批准的工具
# ---------------------------------------------------------------------------


async def test_approval_recovery_hits_another_interrupt_without_extra_side_effect(
    client, test_token, agent_token, test_user, postgres_checkpointer
):
    order = await _order(
        test_user["tenant_id"], test_user["id"], order_no="SO-CH15-SECOND"
    )
    run_id = await _pause_refund_run(
        client, test_token, postgres_checkpointer, order.id
    )
    first_approval = await _approval_of(run_id)

    approved = await client.post(
        f"{APPROVALS_URL}/{first_approval.id}/approve", headers=_auth(agent_token)
    )
    assert approved.status_code == 200

    task = await _claim_recovery()
    # 恢复后模型又请求一次退款：第二次高风险调用必须重新审批。
    second_call = _refund_call(
        order.id, tool_call_id="tc-ch15-refund-2", amount="10.00"
    )
    graph = build_ticket_agent_graph(
        FakeChatModel([second_call]), checkpointer=postgres_checkpointer
    )
    await agent_runs.recover_task(graph, task, 30)

    async with TestSessionLocal() as db:
        run = await db.get(AgentRun, run_id)
        approvals = list(
            (
                await db.scalars(
                    select(Approval)
                    .where(Approval.run_id == run_id)
                    .order_by(Approval.created_at)
                )
            ).all()
        )
        refunds = list(
            (
                await db.scalars(
                    select(Refund).where(Refund.order_id == order.id)
                )
            ).all()
        )
        executions = await db.scalar(
            select(func.count())
            .select_from(ToolExecution)
            .where(ToolExecution.run_id == run_id)
        )

    # 第二次调用没有被自动放行：Run 再次停在等待审批。
    assert run.status == AgentRunStatus.WAITING_APPROVAL
    assert [approval.status for approval in approvals] == [
        ApprovalStatus.APPROVED,
        ApprovalStatus.PENDING,
    ]
    assert approvals[1].tool_call_id == "tc-ch15-refund-2"
    # 只有第一次已批准的退款真正执行，第二次只是审批草稿。
    statuses = {refund.status for refund in refunds}
    assert RefundStatus.SUCCEEDED in statuses
    assert RefundStatus.AWAITING_APPROVAL in statuses
    assert executions == 1
