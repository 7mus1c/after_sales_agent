"""10.8 Run 全链路联调：真实创建 API → Worker 执行 → 事件持久化 → 真实 SSE HTTP 推送。

覆盖范围（本文件内为真实 HTTP/API，不直接调用内部生成器）：
- 创建：POST /api/v1/agent/runs
- 查询：GET /api/v1/agent/runs/{id}
- 订阅：GET /api/v1/agent/runs/{id}/events/stream（含 Last-Event-ID 恢复与终态 drain）
Worker 使用真实 `agent_runs.execute_run()`，只有模型替换为 tests 内的 FakeChatModel，
因此 Graph、事件采集、持久化和 SSE 读取全部是生产代码。
"""

import json
from uuid import UUID, uuid4

import pytest
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.core.security import create_access_token
from app.models.agent_run import AgentRunStatus
from app.models.run_event import RunEventType
from app.services import agent_run_service, run_event_service
from app.services import run_event_stream_service as stream_service
from app.workers import agent_runs
from langchain_core.messages import AIMessage

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"


def _auth(token, **extra):
    return {"Authorization": f"Bearer {token}", **extra}


def _token_for(user):
    return create_access_token(str(user["id"]), str(user["tenant_id"]))


def _stream_url(run_id):
    return f"{RUNS_URL}/{run_id}/events/stream"


async def _submit(client, token, message="查询我的工单"):
    response = await client.post(
        RUNS_URL, json={"message": message}, headers=_auth(token)
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"
    return UUID(response.json()["run_id"])


async def _detail(client, token, run_id):
    response = await client.get(f"{RUNS_URL}/{run_id}", headers=_auth(token))
    assert response.status_code == 200, response.text
    return response.json()


def _two_tool_call_message():
    """一次 agent 决策并发调用两个只读工具：查询不存在工单（业务失败）+ 列表查询（成功）。

    这里刻意使用只读工具，保持第十章的 Step/Tool 事件链路回归；
    高风险写工具的审批暂停链路由第十一章测试覆盖。
    """

    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": "e2e-missing",
                "name": "get_ticket_tool",
                "args": {"ticket_id": str(uuid4())},
            },
            {
                "id": "e2e-list",
                "name": "list_tickets_tool",
                "args": {},
            },
        ],
    )


async def _execute(client, token, model=None) -> UUID:
    """从真实 API 创建 Run，交给真实 Worker 执行到终态，返回 run_id。"""

    run_id = await _submit(client, token)
    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 30)
    assert run is not None
    assert str(run.id) == str(run_id)
    assert run.status == AgentRunStatus.RUNNING and run.attempt == 1

    await agent_runs.execute_run(
        build_ticket_agent_graph(model or FakeChatModel([AIMessage(content="已处理")])),
        run,
        30,
    )
    return run_id


async def _events(run_id):
    async with TestSessionLocal() as db:
        return await run_event_service.list_run_events(db, run_id)


def _blocks(text):
    return [block for block in text.split("\n\n") if block.strip()]


def _parse(block):
    parsed = {}
    for line in block.split("\n"):
        if line.startswith("id: "):
            parsed["id"] = int(line[4:])
        elif line.startswith("event: "):
            parsed["event"] = line[7:]
        elif line.startswith("data: "):
            parsed["data"] = json.loads(line[6:])
    return parsed


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    """把 Worker 和 SSE 服务的 Session 工厂都指向测试库。"""

    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(stream_service, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(stream_service, "POLL_INTERVAL", 0.02)


async def test_run_creation_to_terminal_state_with_full_event_chain(client, test_token):
    """创建 → Worker → 终态，并验证 Run/Step/Tool 事件全部按统一序列持久化。"""

    run_id = await _submit(client, test_token)

    # 创建后：queued、attempt=0，事件里只有 queued 一条
    detail = await _detail(client, test_token, run_id)
    assert detail["status"] == "queued"
    assert detail["attempt"] == 0
    assert detail["run_id"] == str(run_id)

    model = FakeChatModel(
        [_two_tool_call_message(), AIMessage(content="工单已创建，另一条查询失败。")]
    )
    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 30)
    assert run is not None and str(run.id) == str(run_id)
    # 领取后：RUNNING、attempt=1，状态变更与事件同事务
    assert run.status == AgentRunStatus.RUNNING
    assert run.attempt == 1
    await agent_runs.execute_run(build_ticket_agent_graph(model), run, 30)

    detail = await _detail(client, test_token, run_id)
    assert detail["status"] == "completed"
    assert detail["attempt"] == 1
    assert detail["result"] == "工单已创建，另一条查询失败。"
    # 只读工具不会创建工单，因此没有 ticket_id。
    assert detail["ticket_id"] is None

    events = await _events(run_id)

    # 1. seq 单调递增且连续，归属 run_id/attempt 正确
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    assert all(event.run_id == run_id for event in events)
    # 提交时 queued 事件 attempt=0，领取之后的所有事件属于 attempt=1
    assert events[0].attempt == 0
    assert all(event.attempt == 1 for event in events[1:])

    # 2. 状态事件：queued → running → completed，终态事件存在且状态正确
    status_events = [
        event for event in events if event.event_type == RunEventType.STATUS_CHANGED
    ]
    assert [event.status for event in status_events] == [
        AgentRunStatus.QUEUED,
        AgentRunStatus.RUNNING,
        AgentRunStatus.COMPLETED,
    ]
    assert events[-1].event_type == RunEventType.STATUS_CHANGED
    assert events[-1].status == AgentRunStatus.COMPLETED

    # 3. Step 生命周期：agent/tools/agent/complete 全部 start/end 配对
    step_events = [
        event
        for event in events
        if event.event_type
        in (
            RunEventType.STEP_STARTED,
            RunEventType.STEP_COMPLETED,
            RunEventType.STEP_FAILED,
        )
    ]
    assert [event.step_name for event in step_events] == [
        "agent",
        "agent",
        "tools",
        "tools",
        "agent",
        "agent",
        "complete",
        "complete",
    ]
    assert [event.event_type for event in step_events] == [
        RunEventType.STEP_STARTED,
        RunEventType.STEP_COMPLETED,
        RunEventType.STEP_STARTED,
        RunEventType.STEP_COMPLETED,
        RunEventType.STEP_STARTED,
        RunEventType.STEP_COMPLETED,
        RunEventType.STEP_STARTED,
        RunEventType.STEP_COMPLETED,
    ]
    assert all(isinstance(event.step_id, UUID) for event in step_events)
    assert all(event.step_id is not None for event in step_events)

    # 4. Tool 生命周期：两个业务工具各一组 start/completed，成功与业务失败都能表达
    tool_events = [
        event
        for event in events
        if event.event_type
        in (
            RunEventType.TOOL_STARTED,
            RunEventType.TOOL_COMPLETED,
            RunEventType.TOOL_FAILED,
        )
    ]
    assert [event.event_type for event in tool_events] == [
        # 同一 tools 节点内两个工具并发执行：start 先全部出现，再出现 completed
        RunEventType.TOOL_STARTED,
        RunEventType.TOOL_STARTED,
        RunEventType.TOOL_COMPLETED,
        RunEventType.TOOL_COMPLETED,
    ]
    assert {event.tool_name for event in tool_events} == {
        "get_ticket_tool",
        "list_tickets_tool",
    }
    started_ids = {
        event.tool_id
        for event in tool_events
        if event.event_type == RunEventType.TOOL_STARTED
    }
    completed = {
        event.tool_id: event.success
        for event in tool_events
        if event.event_type == RunEventType.TOOL_COMPLETED
    }
    assert set(completed) == started_ids
    assert sorted(completed.values(), key=lambda value: str(value)) == [False, True]
    assert all(event.error is None for event in tool_events)


async def test_sse_http_streams_persisted_events(client, test_token, test_agent):
    """真实 SSE HTTP 路由：认证、帧格式、id 与 seq 一致、终态 drain 后正常结束。"""

    run_id = await _execute(
        client,
        test_token,
        FakeChatModel(
            [
                _two_tool_call_message(),
                AIMessage(content="工单已创建，另一条查询失败。"),
            ]
        ),
    )
    persisted = await _events(run_id)
    assert len(persisted) >= 7

    response = await client.get(_stream_url(run_id), headers=_auth(test_token))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    frames = [_parse(block) for block in _blocks(response.text)]

    # 帧数与持久化事件一致：没有重复推送、没有跳过事件
    assert [frame["id"] for frame in frames] == [event.seq for event in persisted]
    assert all(frame["event"] == "run_event" for frame in frames)
    assert [frame["data"]["seq"] for frame in frames] == [
        event.seq for event in persisted
    ]
    assert all(frame["data"]["run_id"] == str(run_id) for frame in frames)
    # 第一条是提交时的 queued（attempt=0），其余都属于本次执行
    assert frames[0]["data"]["attempt"] == 0
    assert all(frame["data"]["attempt"] == 1 for frame in frames[1:])

    # 推送内容包含 Step 与 Tool 事件，且终态事件在最后（终态 drain 生效）
    event_types = [frame["data"]["event_type"] for frame in frames]
    assert "step_started" in event_types and "step_completed" in event_types
    assert "tool_started" in event_types and "tool_completed" in event_types
    assert frames[-1]["data"]["event_type"] == "status_changed"
    assert frames[-1]["data"]["status"] == "completed"

    # 认证与可见性：无 token 401，同租户非发起人 404，均不会拿到事件
    assert (await client.get(_stream_url(run_id))).status_code == 401
    other = _auth(_token_for(test_agent))
    assert (await client.get(_stream_url(run_id), headers=other)).status_code == 404


async def test_sse_http_last_event_id_resumes_without_gap_or_duplicate(
    client, test_token
):
    """Last-Event-ID 恢复：只补发游标之后的事件，与全量推送互补无重叠。"""

    run_id = await _execute(client, test_token)
    full = [
        _parse(block)
        for block in _blocks(
            (await client.get(_stream_url(run_id), headers=_auth(test_token))).text
        )
    ]
    assert len(full) >= 7
    cursor = full[3]["id"]

    resumed = [
        _parse(block)
        for block in _blocks(
            (
                await client.get(
                    _stream_url(run_id),
                    headers=_auth(test_token, **{"Last-Event-ID": str(cursor)}),
                )
            ).text
        )
    ]

    assert [frame["id"] for frame in resumed] == [
        frame["id"] for frame in full if frame["id"] > cursor
    ]
    # 断点补发不重复：恢复批次与已应用批次没有交集
    assert {frame["id"] for frame in resumed}.isdisjoint(
        {frame["id"] for frame in full if frame["id"] <= cursor}
    )
    assert resumed[-1]["data"]["event_type"] == "status_changed"
    assert resumed[-1]["data"]["status"] == "completed"
