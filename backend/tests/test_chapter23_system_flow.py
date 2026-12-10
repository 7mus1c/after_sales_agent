"""8.23 系统级业务全链路验收。

浏览器之外的完整链路（真实 API + PostgreSQL + Worker + 事件持久化 + SSE）：

    创建工单 → Agent Run → Worker 执行 → 工具调用审批中断
    → 人工审批 → 恢复执行 → 业务结果 → Run 完成 → AuditLog

模型使用确定性替身（`AGENT_MODEL_PROVIDER=fake`），但 Run、Worker、事件、
审批、业务写入与审计全部走生产实现，不做任何 Mock。

故障恢复与 fencing 已有专门测试，本文件不重复：
- tests/test_worker_crash_recovery.py
- tests/test_checkpoint_fencing.py
- tests/test_chapter11_recovery.py / test_chapter15_approval_acceptance.py
"""

import json
from uuid import UUID

import pytest
from sqlalchemy import select

from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.agents.ticket_agent.model import create_ticket_agent_model
from app.core.config import settings
from app.core.security import create_access_token
from app.models.agent_run import AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.audit_log import AuditLog
from app.models.ticket import Ticket
from app.services import (
    agent_run_service,
    recovery_task_service,
    run_event_stream_service as stream_service,
)
from app.workers import agent_runs

from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"
APPROVALS_URL = "/api/v1/agent/approvals"
LEASE_OWNER = "chapter23-worker"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _token_for(identity):
    return create_access_token(str(identity["id"]), str(identity["tenant_id"]))


@pytest.fixture(autouse=True)
def fake_agent_model(monkeypatch):
    """显式启用确定性模型；生产默认仍是 deepseek。"""

    monkeypatch.setattr(settings, "AGENT_MODEL_PROVIDER", "fake")
    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(stream_service, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(stream_service, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(agent_runs, "LEASE_OWNER", LEASE_OWNER)


async def _submit(client, token) -> UUID:
    response = await client.post(
        RUNS_URL,
        json={"message": "创建工单 电池鼓包无法充电"},
        headers=_auth(token),
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    return UUID(response.json()["run_id"])


async def _claim_run() -> object:
    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 30)
    assert run is not None
    return run


async def _claim_recovery():
    async with TestSessionLocal.begin() as db:
        task = await recovery_task_service.claim_next_task(
            db, lease_owner=LEASE_OWNER, lease_seconds=60
        )
    assert task is not None
    return task


def _parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        parsed = {}
        for line in block.split("\n"):
            if line.startswith("id: "):
                parsed["id"] = int(line[4:])
            elif line.startswith("event: "):
                parsed["event"] = line[7:]
            elif line.startswith("data: "):
                parsed["data"] = json.loads(line[6:])
        if "data" in parsed:
            events.append(parsed)
    return events


async def test_full_business_chain_with_approval_and_audit(
    client, test_token, test_agent, test_tenant, postgres_checkpointer
):
    run_id = await _submit(client, test_token)
    run = await _claim_run()
    assert str(run.id) == str(run_id)

    # 真实 Worker 执行：确定性模型请求 create_ticket_tool → 审批中断
    graph = build_ticket_agent_graph(
        create_ticket_agent_model(), checkpointer=postgres_checkpointer
    )
    await agent_runs.execute_run(graph, run, 30)

    detail = await client.get(f"{RUNS_URL}/{run_id}", headers=_auth(test_token))
    assert detail.status_code == 200
    assert detail.json()["status"] == AgentRunStatus.WAITING_APPROVAL

    events = await client.get(
        f"{RUNS_URL}/{run_id}/events", headers=_auth(test_token)
    )
    assert events.status_code == 200
    event_types = {event["event_type"] for event in events.json()}
    assert {"status_changed", "step_started", "tool_started"} <= event_types
    assert "approval_requested" in event_types
    tool_names = {
        event["tool_name"] for event in events.json() if event["tool_name"]
    }
    assert "create_ticket_tool" in tool_names

    async with TestSessionLocal() as db:
        approval_id = await db.scalar(select(Approval.id).where(Approval.run_id == run_id))
    assert approval_id is not None

    # 人工审批：环回真实审批 API
    approved = await client.post(
        f"{APPROVALS_URL}/{approval_id}/approve",
        headers=_auth(_token_for(test_agent)),
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == ApprovalStatus.APPROVED

    # 恢复任务由真实 Worker 从 Checkpoint 继续执行
    task = await _claim_recovery()
    await agent_runs.recover_task(graph, task, 30)

    detail = await client.get(f"{RUNS_URL}/{run_id}", headers=_auth(test_token))
    assert detail.json()["status"] == AgentRunStatus.COMPLETED
    ticket_id = detail.json()["ticket_id"]
    assert ticket_id is not None

    async with TestSessionLocal() as db:
        ticket = await db.get(Ticket, UUID(ticket_id))
        assert ticket is not None
        assert ticket.tenant_id == test_tenant["id"]
        assert ticket.title.startswith("E2E-")

        audits = (
            await db.scalars(
                select(AuditLog).where(AuditLog.tenant_id == test_tenant["id"])
            )
        ).all()
    actions = {audit.action for audit in audits}
    # 建单（工具副作用）与审批决策都必须留痕
    assert "ticket.created" in actions
    assert "approval.requested" in actions
    assert "approval.approved" in actions

    # 终态 SSE：真实 HTTP 流补齐历史事件并关闭
    async with client.stream(
        "GET", f"{RUNS_URL}/{run_id}/events/stream", headers=_auth(test_token)
    ) as response:
        assert response.status_code == 200
        body = (await response.aread()).decode()
    sse_events = _parse_sse(body)
    assert sse_events
    statuses = [
        event["data"]["status"]
        for event in sse_events
        if event["data"]["event_type"] == "status_changed"
    ]
    assert "completed" in statuses
    assert "approval_requested" in {event["data"]["event_type"] for event in sse_events}
