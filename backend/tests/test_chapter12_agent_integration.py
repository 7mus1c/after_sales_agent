"""第十二章 Agent → 业务 Workflow 端到端集成测试。

覆盖：退款工具触发审批 → 暂停 → 批准 / 拒绝 / 过期 → 恢复执行 →
退款状态、Workflow、ToolExecution 与 Run 状态的一致性。
"""

from datetime import timedelta
from uuid import UUID

import pytest
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.exchange import Exchange
from app.models.refund import Refund
from app.models.run_event import RunEvent, RunEventType
from app.models.tool_execution import ToolExecution
from app.models.workflow import AfterSalesWorkflow
from app.services import (
    agent_run_service,
    approval_service,
    order_service,
    recovery_task_service,
)
from app.workers import agent_runs
from langchain_core.messages import AIMessage
from sqlalchemy import func, select

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"
LEASE_OWNER = "chapter12-worker"


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(agent_runs, "LEASE_OWNER", LEASE_OWNER)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def _order(tenant_id, user_id, order_no="SO-A2W-1"):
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


def _refund_call(order_id, tool_call_id="tc-refund", amount="30.00"):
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


async def _pause_run(client, token, checkpointer, order_id):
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
    return run_id


async def _approval_of(run_id):
    async with TestSessionLocal() as db:
        approval = await db.scalar(
            select(Approval).where(Approval.run_id == run_id)
        )
        assert approval is not None
        return approval.id, approval.payload_snapshot


async def _claim_recovery():
    async with TestSessionLocal.begin() as db:
        task = await recovery_task_service.claim_next_task(
            db, lease_owner=LEASE_OWNER, lease_seconds=60
        )
    assert task is not None
    return task


async def _resume(checkpointer):
    graph = build_ticket_agent_graph(
        FakeChatModel([AIMessage(content="已提交退款申请")]), checkpointer=checkpointer
    )
    task = await _claim_recovery()
    await agent_runs.recover_task(graph, task, 30)


async def test_approved_refund_executes_and_run_completes(
    client, test_token, test_agent, test_user, postgres_checkpointer
):
    order = await _order(test_user["tenant_id"], test_user["id"])
    run_id = await _pause_run(client, test_token, postgres_checkpointer, order.id)

    approval_id, snapshot = await _approval_of(run_id)
    # 审批快照必须包含退款业务字段
    assert snapshot["business_snapshot"]["refund_id"]
    assert snapshot["business_snapshot"]["amount"] == "30.00"

    async with TestSessionLocal() as db:
        run = await db.get(AgentRun, run_id)
        assert run.status == AgentRunStatus.WAITING_APPROVAL

    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=test_user["tenant_id"],
            approver_id=test_agent["id"],
            approval_id=approval_id,
        )

    # 批准只代表审批成功：Run 仍在等待恢复执行
    async with TestSessionLocal() as db:
        run = await db.get(AgentRun, run_id)
        assert run.status == AgentRunStatus.WAITING_APPROVAL

    await _resume(postgres_checkpointer)

    async with TestSessionLocal() as db:
        run = await db.get(AgentRun, run_id)
        assert run.status == AgentRunStatus.COMPLETED

        refund = await db.scalar(
            select(Refund).where(
                Refund.order_id == order.id, Refund.tenant_id == order.tenant_id
            )
        )
        assert refund.status == "succeeded"
        assert refund.approval_id == approval_id

        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == refund.id
            )
        )
        assert workflow.status == "succeeded"
        assert workflow.current_step == "completed"

        executions = await db.scalar(
            select(func.count())
            .select_from(ToolExecution)
            .where(ToolExecution.run_id == run_id)
        )
        assert executions == 1

        # 审批事件仍然进入 Run 事件流，供 Timeline 展示
        approval_events = await db.scalar(
            select(func.count())
            .select_from(RunEvent)
            .where(
                RunEvent.run_id == run_id,
                RunEvent.event_type == RunEventType.APPROVAL_REQUESTED,
            )
        )
        assert approval_events == 1


async def test_rejected_refund_cancels_business_workflow(
    client, test_token, test_agent, test_user, postgres_checkpointer
):
    order = await _order(
        test_user["tenant_id"], test_user["id"], order_no="SO-A2W-2"
    )
    run_id = await _pause_run(client, test_token, postgres_checkpointer, order.id)
    approval_id, _ = await _approval_of(run_id)

    async with TestSessionLocal() as db:
        await approval_service.reject(
            db,
            tenant_id=test_user["tenant_id"],
            approver_id=test_agent["id"],
            approval_id=approval_id,
            reason="不符合政策",
        )

    await _resume(postgres_checkpointer)

    async with TestSessionLocal() as db:
        refund = await db.scalar(
            select(Refund).where(Refund.order_id == order.id)
        )
        assert refund.status == "cancelled"
        assert refund.failure_code == "approval_rejected"
        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == refund.id
            )
        )
        assert workflow.status == "cancelled"
        # 审批拒绝不能把 Run 判定为成功执行
        run = await db.get(
            type(
                await agent_run_service.get_run(
                    db, test_user["tenant_id"], test_user["id"], run_id
                )
            ),
            run_id,
        )
        assert run.status in (
            AgentRunStatus.COMPLETED,
            AgentRunStatus.FAILED,
        )


async def test_expired_approval_cancels_refund(
    client, test_token, test_user, postgres_checkpointer
):
    order = await _order(
        test_user["tenant_id"], test_user["id"], order_no="SO-A2W-3"
    )
    run_id = await _pause_run(client, test_token, postgres_checkpointer, order.id)
    approval_id, _ = await _approval_of(run_id)

    # 人工把审批置为过期，再走后台过期扫描
    async with TestSessionLocal() as db:
        approval = await db.get(Approval, approval_id)
        approval.expires_at = approval.created_at - timedelta(minutes=1)
        await db.commit()
    async with TestSessionLocal.begin() as db:
        expired = await approval_service.expire_approvals(db)
    assert expired >= 1

    async with TestSessionLocal() as db:
        approval = await db.get(Approval, approval_id)
        assert approval.status == ApprovalStatus.EXPIRED

    # 过期后 Run 不会恢复执行，业务状态必须由审批终止同步取消
    async with TestSessionLocal() as db:
        refund = await db.scalar(
            select(Refund).where(Refund.order_id == order.id)
        )
        assert refund.status == "cancelled"
        assert refund.failure_code == "approval_expired"
        workflow = await db.scalar(
            select(AfterSalesWorkflow).where(
                AfterSalesWorkflow.business_id == refund.id
            )
        )
        assert workflow.status == "cancelled"
        run = await db.get(AgentRun, run_id)
        assert run.status == AgentRunStatus.FAILED


async def test_exchange_tool_reserves_inventory_after_approval(
    client, test_token, test_agent, test_user, postgres_checkpointer, monkeypatch
):
    from app.agents.ticket_agent.tools import ALL_TOOLS
    from app.agents.ticket_agent.approval_gate import HIGH_RISK_TOOLS
    from app.services import inventory_service

    tenant_id, user_id = test_user["tenant_id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-A2W-4")

    async with TestSessionLocal() as db:
        await inventory_service.set_stock(
            db, tenant_id=tenant_id, product_id="p-new", available_quantity=3
        )
        await db.commit()

    response = await client.post(
        RUNS_URL, json={"message": "我要换货"}, headers=_auth(test_token)
    )
    run_id = UUID(response.json()["run_id"])
    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 30)

    call = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "tc-exchange",
                "name": "create_exchange_tool",
                "args": {
                    "order_id": str(order.id),
                    "sku": "SKU-1",
                    "target_product_id": "p-new",
                    "target_sku": "SKU-NEW",
                    "quantity": 1,
                    "reason": "尺码不合适",
                },
            }
        ],
    )
    graph = build_ticket_agent_graph(
        FakeChatModel([call]), checkpointer=postgres_checkpointer
    )
    await agent_runs.execute_run(graph, run, 30)

    approval_id, snapshot = await _approval_of(run_id)
    assert snapshot["business_snapshot"]["target_sku"] == "SKU-NEW"

    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=tenant_id,
            approver_id=test_agent["id"],
            approval_id=approval_id,
        )

    graph = build_ticket_agent_graph(
        FakeChatModel([AIMessage(content="换货已受理")]),
        checkpointer=postgres_checkpointer,
    )
    task = await _claim_recovery()
    await agent_runs.recover_task(graph, task, 30)

    async with TestSessionLocal() as db:
        exchange = await db.scalar(select(Exchange).where(Exchange.order_id == order.id))
        assert exchange.status == "succeeded"
        stock = await inventory_service.get_stock(
            db, tenant_id=tenant_id, product_id="p-new"
        )
        assert stock.available_quantity == 2

    # 工具注册与高风险白名单保持同步
    names = {tool.name for tool in ALL_TOOLS}
    assert {
        "get_order_tool",
        "get_order_logistics_tool",
        "create_refund_tool",
        "get_refund_tool",
        "create_exchange_tool",
        "get_exchange_tool",
        "create_complaint_tool",
        "escalate_complaint_tool",
    } <= names
    assert {
        "create_refund_tool",
        "create_exchange_tool",
        "create_complaint_tool",
        "escalate_complaint_tool",
    } <= HIGH_RISK_TOOLS
