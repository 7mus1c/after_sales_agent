"""第十一章端到端：审批暂停 → 批准 → 恢复任务 → 工具执行 → Run 完成。"""

from uuid import UUID

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import select

from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.core.security import create_access_token
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.ticket import Ticket
from app.services import agent_run_service, recovery_task_service
from app.workers import agent_runs

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"
APPROVALS_URL = "/api/v1/agent/approvals"
LEASE_OWNER = "test-worker"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _token_for(user):
    return create_access_token(str(user["id"]), str(user["tenant_id"]))


def _create_ticket_call(tool_call_id="tc-create"):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": tool_call_id,
                "name": "create_ticket_tool",
                "args": {"title": "审批联调工单", "description": "合成测试输入"},
            }
        ],
    )


async def _submit(client, token) -> UUID:
    response = await client.post(
        RUNS_URL, json={"message": "创建工单"}, headers=_auth(token)
    )
    assert response.status_code == 202, response.text
    return UUID(response.json()["run_id"])


async def _claim() -> AgentRun:
    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 30)
    assert run is not None
    return run


async def _detail(client, token, run_id):
    response = await client.get(f"{RUNS_URL}/{run_id}", headers=_auth(token))
    assert response.status_code == 200, response.text
    return response.json()


async def _approval_id(run_id) -> UUID:
    async with TestSessionLocal() as db:
        approval_id = await db.scalar(
            select(Approval.id).where(Approval.run_id == run_id)
        )
    assert approval_id is not None
    return approval_id


async def _claim_recovery():
    async with TestSessionLocal.begin() as db:
        task = await recovery_task_service.claim_next_task(
            db, lease_owner=LEASE_OWNER, lease_seconds=60
        )
    assert task is not None
    return task


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(agent_runs, "LEASE_OWNER", LEASE_OWNER)


async def test_create_run_pauses_then_approve_and_recover(
    client, test_token, test_agent, test_tenant, postgres_checkpointer
):
    run_id = await _submit(client, test_token)
    run = await _claim()
    model = FakeChatModel([_create_ticket_call(), AIMessage(content="工单已创建")])
    graph = build_ticket_agent_graph(model, checkpointer=postgres_checkpointer)

    await agent_runs.execute_run(graph, run, 30)

    detail = await _detail(client, test_token, run_id)
    assert detail["status"] == AgentRunStatus.WAITING_APPROVAL
    assert detail["attempt"] == 1

    approval_id = await _approval_id(run_id)
    response = await client.post(
        f"{APPROVALS_URL}/{approval_id}/approve", headers=_auth(_token_for(test_agent))
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == ApprovalStatus.APPROVED

    task = await _claim_recovery()
    await agent_runs.recover_task(graph, task, 30)

    detail = await _detail(client, test_token, run_id)
    assert detail["status"] == AgentRunStatus.COMPLETED
    assert detail["result"] == "工单已创建"
    async with TestSessionLocal() as db:
        tickets = (
            await db.scalars(
                select(Ticket).where(Ticket.tenant_id == test_tenant["id"])
            )
        ).all()
    assert len(tickets) == 1
    assert str(tickets[0].id) == detail["ticket_id"]
