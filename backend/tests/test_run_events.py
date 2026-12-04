"""验证 Run 写回结果时留下可查询的状态事件。"""

import asyncio

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.core.security import create_access_token
from app.models.agent_run import AgentRun, AgentRunStatus
from app.services import agent_run_service, run_event_service
from app.workers import agent_runs
from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"
MODEL_UNAVAILABLE = "模型服务暂时不可用，请稍后重试。"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _token_for(user):
    return create_access_token(str(user["id"]), str(user["tenant_id"]))


async def _submit(client, token, message="查询我的工单"):
    response = await client.post(
        RUNS_URL, json={"message": message}, headers=_auth(token)
    )
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


async def _claim():
    """模拟 Worker 领取任务并提交领取事务。"""

    async with TestSessionLocal.begin() as db:
        return await agent_run_service.claim_next_run(db, 30)


async def _detail(client, token, run_id):
    response = await client.get(f"{RUNS_URL}/{run_id}", headers=_auth(token))
    assert response.status_code == 200, response.text
    return response.json()


async def _events(client, token, run_id, after_seq=None):
    url = f"{RUNS_URL}/{run_id}/events"
    if after_seq is not None:
        url = f"{url}?after_seq={after_seq}"
    response = await client.get(url, headers=_auth(token))
    assert response.status_code == 200, response.text
    return response.json()


def _timeline(events):
    return [
        (event["seq"], event["status"], event["attempt"], event["error"])
        for event in events
    ]


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    """将 Worker 指向测试数据库，并缩短检查取消状态的间隔。"""

    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)


async def test_failed_attempt_survives_retry(client, test_token):
    """第一次尝试失败后重试成功，失败原因和时间仍能从事件里查到。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    failing = FakeChatModel([RuntimeError("synthetic model failure")])
    await agent_runs.execute_run(build_ticket_agent_graph(failing), run, 30)

    events = await _events(client, test_token, run_id)
    assert _timeline(events) == [(1, "failed", 1, MODEL_UNAVAILABLE)]
    assert events[0]["event_type"] == "status_changed"
    assert events[0]["created_at"]

    retry = await client.post(
        f"{RUNS_URL}/{run_id}/retry",
        headers=_auth(test_token),
        json={"attempt": 1},
    )
    assert retry.status_code == 202
    # agent_runs.error 已被重试清空，事件里仍留着第一次的原因。
    assert (await _detail(client, test_token, run_id))["error"] is None
    assert _timeline(await _events(client, test_token, run_id)) == [
        (1, "failed", 1, MODEL_UNAVAILABLE)
    ]

    retried = await _claim()
    assert retried.attempt == 2
    model = FakeChatModel([AIMessage(content="已处理")])
    await agent_runs.execute_run(build_ticket_agent_graph(model), retried, 30)

    events = await _events(client, test_token, run_id)
    assert _timeline(events) == [
        (1, "failed", 1, MODEL_UNAVAILABLE),
        (2, "completed", 2, None),
    ]
    # after_seq 从指定序号之后接着取，供之后的断线补齐使用。
    assert await _events(client, test_token, run_id, after_seq=1) == [events[1]]
    assert await _events(client, test_token, run_id, after_seq=2) == []


async def test_events_are_visible_only_to_the_owner(client, test_token, test_agent):
    """未登录返回 401，同租户的其他用户看不到别人的事件。"""

    run_id = await _submit(client, test_token)
    url = f"{RUNS_URL}/{run_id}/events"
    assert (await client.get(url)).status_code == 401
    assert (
        await client.get(url, headers=_auth(_token_for(test_agent)))
    ).status_code == 404
    assert await _events(client, test_token, run_id) == []


async def test_stale_write_back_records_no_event(client, test_token):
    """Run 已被取消后，旧 Worker 的写回不生效，也不会留下 completed 事件。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    cancelled = await client.post(
        f"{RUNS_URL}/{run_id}/cancel", headers=_auth(test_token)
    )
    assert cancelled.status_code == 200

    async with TestSessionLocal.begin() as db:
        assert not await agent_run_service.complete_run(
            db, run, result="过期结果", ticket_id=None
        )
    events = await _events(client, test_token, run_id)
    assert [event for event in events if event["status"] == "completed"] == []


async def test_rolled_back_write_back_leaves_no_event(client, test_token):
    """写回事务回滚时，状态和事件一起消失，不会出现有事件没状态。"""

    run_id = await _submit(client, test_token)
    run = await _claim()

    async def write_back_then_fail(db: AsyncSession):
        assert await agent_run_service.complete_run(
            db, run, result="不会生效的结果", ticket_id=None
        )
        # 事务内事件已经写入，回滚后它应当随状态一起消失。
        assert len(await run_event_service.list_run_events(db, run_id)) == 1
        raise RuntimeError("synthetic failure before commit")

    with pytest.raises(RuntimeError, match="synthetic failure before commit"):
        async with TestSessionLocal.begin() as db:
            await write_back_then_fail(db)

    detail = await _detail(client, test_token, run_id)
    assert detail["status"] == "running" and detail["result"] is None
    assert await _events(client, test_token, run_id) == []


async def test_concurrent_writers_get_distinct_sequence_numbers(client, test_token):
    """多个写入方同时给同一条 Run 记事件时，先锁行再取号，序号不会重复。"""

    run_id = await _submit(client, test_token)

    async def writer(status):
        async with TestSessionLocal.begin() as db:
            # 与 cancel_run、retry_run 相同：先锁住 Run 行，提交时才释放。
            await db.scalar(
                select(AgentRun).where(AgentRun.id == run_id).with_for_update()
            )
            await run_event_service.record_status_event(
                db, run_id, status=status, attempt=0
            )

    statuses = [
        AgentRunStatus.RUNNING,
        AgentRunStatus.CANCELLED,
        AgentRunStatus.COMPLETED,
    ]
    # 谁先拿到锁不确定，所以只断言序号集合和状态集合，不断言顺序。
    await asyncio.gather(*(writer(status) for status in statuses))

    events = await _events(client, test_token, run_id)
    assert sorted(event["seq"] for event in events) == [1, 2, 3]
    assert sorted(event["status"] for event in events) == sorted(
        status.value for status in statuses
    )
