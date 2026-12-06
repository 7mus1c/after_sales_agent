"""PostgreSQL Checkpointer / Interrupt / Resume 集成测试。

使用真实 PostgreSQL Checkpointer：暂停后用全新的 Graph 实例读取同一个
thread_id，模拟 Worker 进程重启；恢复不会重新创建 Run，也不会重复审批。
"""

from uuid import UUID

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import func, select

from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.ticket import Ticket
from app.services import agent_run_service, approval_service, recovery_task_service
from app.workers import agent_runs

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"
LEASE_OWNER = "restart-worker"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _create_ticket_call(tool_call_id="tc-checkpoint"):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": tool_call_id,
                "name": "create_ticket_tool",
                "args": {"title": "Checkpoint 工单", "description": "合成输入"},
            }
        ],
    )


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(agent_runs, "LEASE_OWNER", LEASE_OWNER)


async def _pause_run(client, token, checkpointer, tool_call_id="tc-checkpoint"):
    response = await client.post(
        RUNS_URL, json={"message": "创建工单"}, headers=_auth(token)
    )
    assert response.status_code == 202, response.text
    run_id = UUID(response.json()["run_id"])
    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 30)
    assert run is not None and run.id == run_id

    model = FakeChatModel([_create_ticket_call(tool_call_id)])
    graph = build_ticket_agent_graph(model, checkpointer=checkpointer)
    await agent_runs.execute_run(graph, run, 30)
    return run_id, run


async def _approve(tenant_id, approver_id, run_id):
    async with TestSessionLocal() as db:
        approval = await db.scalar(select(Approval).where(Approval.run_id == run_id))
        assert approval is not None
        approval_id = approval.id
    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=tenant_id,
            approver_id=approver_id,
            approval_id=approval_id,
        )
    return approval_id


async def _claim_recovery():
    async with TestSessionLocal.begin() as db:
        task = await recovery_task_service.claim_next_task(
            db, lease_owner=LEASE_OWNER, lease_seconds=60
        )
    assert task is not None
    return task


async def test_interrupt_is_persisted_in_checkpoint(
    client, test_token, postgres_checkpointer
):
    run_id, run = await _pause_run(client, test_token, postgres_checkpointer)

    config = {
        "configurable": {"thread_id": agent_run_service.langgraph_thread_id(run)}
    }
    # 新 Graph 实例（模拟另一个进程）也能读到同一个 Checkpoint。
    fresh_graph = build_ticket_agent_graph(
        FakeChatModel([]), checkpointer=postgres_checkpointer
    )
    snapshot = await fresh_graph.aget_state(config)

    assert snapshot.next == ("tools",)
    assert len(snapshot.interrupts) == 1
    assert snapshot.interrupts[0].value["tool_name"] == "create_ticket_tool"

    async with TestSessionLocal() as db:
        approval = await db.scalar(select(Approval).where(Approval.run_id == run_id))
    assert snapshot.interrupts[0].value["approval_id"] == str(approval.id)


async def test_restart_worker_resumes_original_thread_without_duplicate_approval(
    client, test_token, test_agent, postgres_checkpointer
):
    run_id, run = await _pause_run(client, test_token, postgres_checkpointer)
    approval_id = await _approve(test_agent["tenant_id"], test_agent["id"], run_id)

    async with TestSessionLocal() as db:
        approval_count = await db.scalar(
            select(func.count()).select_from(Approval).where(Approval.run_id == run_id)
        )
    assert approval_count == 1

    # Worker 重启：新的 Graph、新的模型实例，只保留 thread_id。
    restarted_graph = build_ticket_agent_graph(
        FakeChatModel([AIMessage(content="重启后完成")]),
        checkpointer=postgres_checkpointer,
    )
    await agent_runs.recover_task(restarted_graph, await _claim_recovery(), 30)

    async with TestSessionLocal() as db:
        approval_count = await db.scalar(
            select(func.count()).select_from(Approval).where(Approval.run_id == run_id)
        )
        approval = await db.get(Approval, approval_id)
        tickets = (
            await db.scalars(
                select(Ticket).where(Ticket.tenant_id == test_agent["tenant_id"])
            )
        ).all()
        refreshed_run = await db.get(AgentRun, run_id)

    assert approval_count == 1
    assert approval.status == ApprovalStatus.APPROVED
    assert len(tickets) == 1
    assert refreshed_run.status == AgentRunStatus.COMPLETED
    assert refreshed_run.result == "重启后完成"
    # 恢复后继续执行剩余节点：attempt 不变、thread_id 不变。
    assert refreshed_run.attempt == 1


async def test_rejected_approval_never_executes_tool(
    client, test_token, test_agent, postgres_checkpointer
):
    run_id, run = await _pause_run(client, test_token, postgres_checkpointer)

    async with TestSessionLocal() as db:
        approval = await db.scalar(select(Approval).where(Approval.run_id == run_id))
        approval_id = approval.id
    async with TestSessionLocal() as db:
        await approval_service.reject(
            db,
            tenant_id=test_agent["tenant_id"],
            approver_id=test_agent["id"],
            approval_id=approval_id,
            reason="不允许",
        )

    restarted_graph = build_ticket_agent_graph(
        FakeChatModel([AIMessage(content="已拒绝，未创建")]),
        checkpointer=postgres_checkpointer,
    )
    await agent_runs.recover_task(restarted_graph, await _claim_recovery(), 30)

    async with TestSessionLocal() as db:
        tickets = (
            await db.scalars(
                select(Ticket).where(Ticket.tenant_id == test_agent["tenant_id"])
            )
        ).all()
        refreshed_run = await db.get(AgentRun, run_id)
    assert tickets == []
    assert refreshed_run.status == AgentRunStatus.COMPLETED


async def test_different_runs_use_different_thread_ids(
    client, test_token, postgres_checkpointer
):
    first = await client.post(
        RUNS_URL, json={"message": "第一单"}, headers=_auth(test_token)
    )
    second = await client.post(
        RUNS_URL, json={"message": "第二单"}, headers=_auth(test_token)
    )
    async with TestSessionLocal.begin() as db:
        first_run = await agent_run_service.claim_next_run(db, 30)
    async with TestSessionLocal.begin() as db:
        second_run = await agent_run_service.claim_next_run(db, 30)

    assert first_run is not None and second_run is not None
    assert str(first_run.id) == first.json()["run_id"]
    assert str(second_run.id) == second.json()["run_id"]
    assert first_run.thread_id != second_run.thread_id
    assert agent_run_service.langgraph_thread_id(first_run) != (
        agent_run_service.langgraph_thread_id(second_run)
    )
