import asyncio
from uuid import UUID

import pytest
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.core.security import create_access_token
from app.models import (
    AgentRun,
    Permission,
    Role,
    RolePermission,
    Tenant,
    Ticket,
    User,
    UserRole,
)
from app.models.agent_run import AgentRunStatus
from app.models.run_event import RunEventType
from app.services import agent_run_service, run_event_service
from app.workers import agent_runs
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from sqlalchemy import delete, func, select, update

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.auth import create_test_user
from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _token_for(user):
    return create_access_token(str(user["id"]), str(user["tenant_id"]))


async def _submit(client, token, message="查询我的工单"):
    response = await client.post(
        RUNS_URL, json={"message": message}, headers=_auth(token)
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    return UUID(response.json()["run_id"])


async def _claim(timeout=30):
    """模拟 Worker 领取任务并提交领取事务，供 API 和执行测试共用。"""

    async with TestSessionLocal.begin() as db:
        return await agent_run_service.claim_next_run(db, timeout)


async def _detail(client, token, run_id):
    response = await client.get(f"{RUNS_URL}/{run_id}", headers=_auth(token))
    assert response.status_code == 200, response.text
    return response.json()


async def _tickets(tenant_id):
    async with TestSessionLocal() as db:
        return (
            await db.scalars(select(Ticket).where(Ticket.tenant_id == tenant_id))
        ).all()


def _create_ticket_call():
    """构造模型要求调用创建工单工具的消息。"""

    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": "create-test-ticket",
                "name": "create_ticket_tool",
                "args": {"title": "自动化测试工单", "description": "合成测试输入"},
            }
        ],
    )


class BlockingAfterTicketWrite(FakeChatModel):
    """先让模型请求创建工单，再暂停下次模型调用，留出中断时机。"""

    def __init__(self, reached):
        super().__init__([_create_ticket_call()])
        self.reached = reached

    def bind_tools(self, tools):
        """在工具返回后通知测试，可以发起取消或等待超时。"""

        model = super().bind_tools(tools)

        async def invoke(prompt):
            if self.invocation_count == 1:
                self.reached.set()
                await asyncio.Future()
            return await model.ainvoke(prompt)

        return RunnableLambda(invoke)


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    """将 Worker 指向测试数据库，并缩短检查取消状态的间隔。"""

    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)


async def test_concurrent_submission_and_claim(client, test_token):
    """验证并发重复提交只产生一条 Run，多个 Worker 可以分别领取不同记录。"""

    headers = {**_auth(test_token), "Idempotency-Key": "same-submission"}
    payload = {"message": "查询我的工单"}
    first, duplicate = await asyncio.gather(
        client.post(RUNS_URL, json=payload, headers=headers),
        client.post(RUNS_URL, json=payload, headers=headers),
    )
    assert first.status_code == duplicate.status_code == 202
    assert first.json() == duplicate.json()
    conflicting = await client.post(
        RUNS_URL, json={"message": "另一条消息"}, headers=headers
    )
    assert conflicting.status_code == 409
    first_id = UUID(first.json()["run_id"])
    second_id = await _submit(client, test_token)

    async with TestSessionLocal.begin() as first_db:
        first_claim = await agent_run_service.claim_next_run(first_db, 30)
        # 第一笔领取事务尚未提交，第二笔应跳过被锁的记录，直接领取下一条。
        second_claim = await asyncio.wait_for(_claim(), timeout=3)
        assert {first_claim.id, second_claim.id} == {first_id, second_id}
        assert first_claim.attempt == second_claim.attempt == 1
    assert await _claim() is None


async def test_run_visibility_and_queued_cancellation(
    client, test_token, test_agent, test_tenant
):
    """验证租户和发起人范围，以及排队任务重复取消的行为。"""

    run_id = await _submit(client, test_token)
    url = f"{RUNS_URL}/{run_id}"
    assert (await client.get(url)).status_code == 401
    same_tenant = _auth(_token_for(test_agent))
    assert (await client.get(url, headers=same_tenant)).status_code == 404
    assert (await client.post(f"{url}/cancel", headers=same_tenant)).status_code == 404
    assert (await client.get(RUNS_URL, headers=same_tenant)).json() == []

    async with TestSessionLocal.begin() as db:
        other_tenant = Tenant(
            code=f"other-{test_tenant['code']}", name="Other test tenant"
        )
        db.add(other_tenant)
        await db.flush()
        role = Role(tenant_id=other_tenant.id, name="Customer", code="customer")
        db.add(role)
        await db.flush()
        permission_id = await db.scalar(
            select(Permission.id).where(Permission.code == "ticket:read")
        )
        db.add(RolePermission(role_id=role.id, permission_id=permission_id))

    try:
        other_user = await create_test_user(
            other_tenant.id, other_tenant.code, role.id, "other", "other@example.com"
        )
        other_headers = _auth(_token_for(other_user))
        assert (await client.get(url, headers=other_headers)).status_code == 404
        async with TestSessionLocal.begin() as db:
            await db.execute(
                delete(UserRole).where(UserRole.tenant_id == other_tenant.id)
            )
        assert (await client.get(RUNS_URL, headers=other_headers)).status_code == 403
    finally:
        async with TestSessionLocal.begin() as db:
            await db.execute(
                delete(UserRole).where(UserRole.tenant_id == other_tenant.id)
            )
            await db.execute(delete(User).where(User.tenant_id == other_tenant.id))
            await db.execute(
                delete(RolePermission).where(RolePermission.role_id == role.id)
            )
            await db.execute(delete(Role).where(Role.id == role.id))
            await db.execute(delete(Tenant).where(Tenant.id == other_tenant.id))

    owner = _auth(test_token)
    for _ in range(2):
        cancelled = await client.post(f"{url}/cancel", headers=owner)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert cancelled.json()["attempt"] == 0
    assert await _claim() is None
    listed = await client.get(RUNS_URL, headers=owner)
    assert listed.status_code == 200
    assert [row["run_id"] for row in listed.json()] == [str(run_id)]


async def test_failure_rolls_back_ticket_and_retry_commits_once(
    client, test_token, test_tenant
):
    """模拟工单写入后模型失败，验证回滚、并发重试和成功后的重复执行。"""

    run_id = await _submit(client, test_token, "创建工单")
    run = await _claim()
    failing = FakeChatModel(
        [_create_ticket_call(), RuntimeError("synthetic model failure")]
    )
    await agent_runs.execute_run(build_ticket_agent_graph(failing), run, 30)
    failed = await _detail(client, test_token, run_id)
    assert failed["status"] == "failed" and failed["error"] and failed["result"] is None
    assert await _tickets(test_tenant["id"]) == []

    retry_url = f"{RUNS_URL}/{run_id}/retry"
    first, duplicate = await asyncio.gather(
        *[
            client.post(retry_url, headers=_auth(test_token), json={"attempt": 1})
            for _ in range(2)
        ]
    )
    assert sorted([first.status_code, duplicate.status_code]) == [202, 409]
    retry = await _claim()
    assert retry.id == run.id and retry.attempt == 2
    async with TestSessionLocal.begin() as db:
        assert not await agent_run_service.complete_run(
            db, run, result="过期结果", ticket_id=None
        )

    for _ in range(2):
        model = FakeChatModel([_create_ticket_call(), AIMessage(content="已创建")])
        await agent_runs.execute_run(build_ticket_agent_graph(model), retry, 30)
    completed = await _detail(client, test_token, run_id)
    tickets = await _tickets(test_tenant["id"])
    assert completed["status"] == "completed" and completed["result"] == "已创建"
    assert completed["attempt"] == 2 and completed["error"] is None
    assert [str(ticket.id) for ticket in tickets] == [completed["ticket_id"]]
    assert (
        await client.post(retry_url, headers=_auth(test_token), json={"attempt": 2})
    ).status_code == 409


@pytest.mark.parametrize("cancel", [True, False], ids=["cancel", "timeout"])
async def test_interrupt_after_ticket_write_rolls_back(
    client, test_token, test_tenant, cancel
):
    """在工单写入后中断执行，验证取消和超时都会回滚工单。"""

    run_id = await _submit(client, test_token, "创建工单")
    timeout = 30 if cancel else 1
    run = await _claim(timeout)
    reached = asyncio.Event()
    graph = build_ticket_agent_graph(BlockingAfterTicketWrite(reached))
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(agent_runs.execute_run(graph, run, timeout))
        await asyncio.wait_for(reached.wait(), timeout=3)
        assert (await _detail(client, test_token, run_id))["status"] == "running"
        assert await _tickets(test_tenant["id"]) == []
        if cancel:
            response = await client.post(
                f"{RUNS_URL}/{run_id}/cancel", headers=_auth(test_token)
            )
            assert response.status_code == 200
    detail = await _detail(client, test_token, run_id)
    assert detail["status"] == ("cancelled" if cancel else "failed")
    assert detail["error"] == (None if cancel else agent_run_service.TIMEOUT_ERROR)
    assert await _tickets(test_tenant["id"]) == []


async def test_restarted_worker_expires_abandoned_attempt(client, test_token):
    """模拟 Worker 退出后留下的过期任务，验证扫描和旧结果写回限制。"""

    run_id = await _submit(client, test_token)
    abandoned = await _claim()
    async with TestSessionLocal.begin() as db:
        await db.execute(
            update(AgentRun).where(AgentRun.id == run_id).values(deadline_at=func.now())
        )
        await agent_run_service.expire_runs(db)
    detail = await _detail(client, test_token, run_id)
    assert detail["status"] == "failed"
    assert detail["error"] == agent_run_service.TIMEOUT_ERROR
    async with TestSessionLocal.begin() as db:
        events = await run_event_service.list_run_events(db, run_id)
    assert [(e.seq, e.status, e.attempt, e.error) for e in events] == [
        (1, AgentRunStatus.QUEUED, 0, None),
        (2, AgentRunStatus.RUNNING, 1, None),
        (3, AgentRunStatus.FAILED, 1, agent_run_service.TIMEOUT_ERROR),
    ]
    async with TestSessionLocal.begin() as db:
        assert not await agent_run_service.complete_run(
            db, abandoned, result="过期结果", ticket_id=None
        )
    async with TestSessionLocal.begin() as db:
        events = await run_event_service.list_run_events(db, run_id)
    assert all(e.status != AgentRunStatus.COMPLETED for e in events)

async def test_worker_records_step_lifecycle_events(client, test_token):
    """Worker 走 astream_events 采集路径：正常执行产生完整 Step 生命周期。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    model = FakeChatModel([AIMessage(content="已处理")])
    await agent_runs.execute_run(build_ticket_agent_graph(model), run, 30)

    detail = await _detail(client, test_token, run_id)
    assert detail["status"] == "completed" and detail["result"] == "已处理"

    async with TestSessionLocal.begin() as db:
        events = await run_event_service.list_run_events(db, run_id)
    assert [(e.seq, e.event_type, e.step_name) for e in events] == [
        (1, RunEventType.STATUS_CHANGED, None),
        (2, RunEventType.STATUS_CHANGED, None),
        (3, RunEventType.STEP_STARTED, "agent"),
        (4, RunEventType.STEP_COMPLETED, "agent"),
        (5, RunEventType.STEP_STARTED, "complete"),
        (6, RunEventType.STEP_COMPLETED, "complete"),
        (7, RunEventType.STATUS_CHANGED, None),
    ]
    assert all(
        isinstance(e.step_id, UUID)
        for e in events
        if e.event_type != RunEventType.STATUS_CHANGED
    )
    assert all(e.step_name is None for e in events if e.event_type == RunEventType.STATUS_CHANGED)
