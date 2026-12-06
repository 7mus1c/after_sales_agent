"""10.3 Step 事件采集：run_ticket_agent 的事件持久化验证。

使用 FakeChatModel 与真实 build_ticket_agent_graph，不调用真实模型。
Step 事件通过独立短事务写入，不依赖工单长事务的提交。
"""

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from app.agents.ticket_agent.application import run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.agents.ticket_agent.state import TicketAgentState
from app.models import Ticket
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.run_event import RunEventType
from app.services import agent_run_service, run_event_service
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import END, START, StateGraph
from sqlalchemy import select
from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal


@pytest_asyncio.fixture
async def ticket_agent_context(test_user):
    """与 tests/agents/ticket_agent/conftest.py 相同的上下文 fixture。"""

    async with TestSessionLocal() as db:
        yield TicketAgentContext(
            db=db,
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
        )



def _create_ticket_call():
    """构造模型请求调用创建工单工具的消息。"""

    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": "step-test-create",
                "name": "create_ticket_tool",
                "args": {"title": "Step 事件测试工单", "description": "合成测试输入"},
            }
        ],
    )


async def _create_run(test_user, message="查询工单") -> UUID:
    """直接创建一条 QUEUED 状态的 Run 并写入 queued 事件。"""

    async with TestSessionLocal.begin() as db:
        run = AgentRun(
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
            message=message,
            status=AgentRunStatus.QUEUED,
            attempt=0,
        )
        db.add(run)
        await db.flush()
        await run_event_service.record_status_event(
            db, run.id, status=AgentRunStatus.QUEUED, attempt=0
        )
        # asyncpg 返回自己的 UUID 类型，统一转成标准 UUID
        return UUID(str(run.id))


async def _claim_run():
    """模拟 Worker 领取：RUNNING + attempt=1 + running 事件。"""

    async with TestSessionLocal.begin() as db:
        return await agent_run_service.claim_next_run(db, 30)


async def _step_events(run_id: UUID):
    """读取全部事件的 (seq, event_type, status, attempt, step_id, step_name, error)。"""

    async with TestSessionLocal() as db:
        events = await run_event_service.list_run_events(db, run_id)
        return [
            (
                event.seq,
                event.event_type,
                event.status,
                event.attempt,
                event.step_id,
                event.step_name,
                event.error,
            )
            for event in events
        ]


def _step_only(events):
    """过滤掉 status_changed 与 Tool 事件，只保留 Step 事件。"""

    return [
        event
        for event in events
        if event[1]
        in (
            RunEventType.STEP_STARTED,
            RunEventType.STEP_COMPLETED,
            RunEventType.STEP_FAILED,
        )
    ]


def _types(events):
    return [(event[1], event[5]) for event in events]


async def test_a_normal_execution_records_step_lifecycle(
    test_user, ticket_agent_context
):
    """测试 A：正常执行采集 agent 与 complete 的完整生命周期。"""

    run_id = await _create_run(test_user)
    claim = await _claim_run()
    assert claim.attempt == 1

    graph = build_ticket_agent_graph(FakeChatModel([AIMessage(content="回答")]))
    state = await run_ticket_agent(
        graph,
        "你好",
        ticket_agent_context,
        run_id=run_id,
        attempt=1,
        event_session_factory=TestSessionLocal,
    )

    # 最终 Graph State 正确返回
    assert state["task_status"] == "completed"
    assert state["messages"][-1].content == "回答"

    events = await _step_events(run_id)
    # RunEvent seq 连续递增；agent 与 complete 各一对 start/end
    assert [(event[0], event[1]) for event in events] == [
        (1, RunEventType.STATUS_CHANGED),
        (2, RunEventType.STATUS_CHANGED),
        (3, RunEventType.STEP_STARTED),
        (4, RunEventType.STEP_COMPLETED),
        (5, RunEventType.STEP_STARTED),
        (6, RunEventType.STEP_COMPLETED),
    ]

    agent_started, agent_completed = events[2], events[3]
    complete_started, complete_completed = events[4], events[5]

    # step_id 是合法 UUID，同一节点 start/end 的 step_id 相同
    assert isinstance(agent_started[4], UUID)
    assert agent_started[4] == agent_completed[4]
    assert complete_started[4] == complete_completed[4]
    assert agent_started[4] != complete_started[4]

    # step_name 与 attempt 正确；Step 事件 status 为 NULL
    assert agent_started[5] == agent_completed[5] == "agent"
    assert complete_started[5] == complete_completed[5] == "complete"
    assert all(event[3] == 1 for event in events[2:])
    assert all(event[2] is None for event in events[2:])


async def test_b_agent_caught_exception_records_step_failed(
    test_user, ticket_agent_context
):
    """测试 B：Agent 内部捕获模型异常 → agent 记为 STEP_FAILED。

    error 节点正常结束记为 STEP_COMPLETED；complete 不应出现。
    """

    run_id = await _create_run(test_user)
    await _claim_run()

    graph = build_ticket_agent_graph(FakeChatModel([RuntimeError("模型挂了")]))
    state = await run_ticket_agent(
        graph,
        "查询工单",
        ticket_agent_context,
        run_id=run_id,
        attempt=1,
        event_session_factory=TestSessionLocal,
    )
    assert state["task_status"] == "failed"

    events = _step_only(await _step_events(run_id))
    assert _types(events) == [
        (RunEventType.STEP_STARTED, "agent"),
        (RunEventType.STEP_FAILED, "agent"),
        (RunEventType.STEP_STARTED, "error"),
        (RunEventType.STEP_COMPLETED, "error"),
    ]
    # error 字段保存节点输出的安全错误信息
    assert events[1][6] == "模型服务暂时不可用，请稍后重试。"
    assert events[1][4] == events[0][4]
    assert not any(name == "complete" for _, name in _types(events))


async def test_c_tools_node_captured_without_internal_events(
    test_user, ticket_agent_context
):
    """测试 C/D：tools 节点被采集，agent 两次执行有独立 step_id。

    工具调用后再次进入 agent：每次执行的 run_id 独立，
    start/end 正确配对，不因 step_name 相同而覆盖前一次事件。
    """

    run_id = await _create_run(test_user)
    await _claim_run()

    fake_model = FakeChatModel(
        [_create_ticket_call(), AIMessage(content="工单已成功创建。")]
    )
    graph = build_ticket_agent_graph(fake_model)
    state = await run_ticket_agent(
        graph,
        "帮我创建一个售后工单",
        ticket_agent_context,
        run_id=run_id,
        attempt=1,
        event_session_factory=TestSessionLocal,
    )
    assert state["task_status"] == "completed"

    events = _step_only(await _step_events(run_id))
    # tools 节点被采集；不把工具内部 Runnable 写成额外 Step
    assert _types(events) == [
        (RunEventType.STEP_STARTED, "agent"),
        (RunEventType.STEP_COMPLETED, "agent"),
        (RunEventType.STEP_STARTED, "tools"),
        (RunEventType.STEP_COMPLETED, "tools"),
        (RunEventType.STEP_STARTED, "agent"),
        (RunEventType.STEP_COMPLETED, "agent"),
        (RunEventType.STEP_STARTED, "complete"),
        (RunEventType.STEP_COMPLETED, "complete"),
    ]

    first_agent = events[0]
    second_agent = events[4]
    # 同一节点多次执行：step_id 独立
    assert first_agent[4] != second_agent[4]
    assert first_agent[5] == second_agent[5] == "agent"
    # 每次 start/end 正确配对
    assert events[1][4] == first_agent[4]
    assert events[5][4] == second_agent[4]

    tools_started, tools_completed = events[2], events[3]
    assert tools_started[4] == tools_completed[4]
    assert tools_started[5] == "tools"

    # 工单确实被工具写入（说明 tools 节点真实执行过）
    async with TestSessionLocal() as db:
        tickets = (
            await db.scalars(
                select(Ticket).where(Ticket.tenant_id == test_user["tenant_id"])
            )
        ).all()
    assert len(tickets) == 1


async def test_e_real_node_exception_writes_step_failed(
    test_user, ticket_agent_context
):
    """测试 E：节点真正抛异常时，未终结 Step 补写 STEP_FAILED。

    langgraph 1.2.24 不发出 on_chain_error；事件流迭代直接抛出异常，
    异常向上传播且不能返回不完整的成功 State。
    """

    run_id = await _create_run(test_user)
    await _claim_run()

    async def boom_node(state):
        raise RuntimeError("真实节点异常")

    builder = StateGraph(TicketAgentState)
    builder.add_node("agent", boom_node)
    builder.add_edge(START, "agent")
    builder.add_edge("agent", END)
    graph = builder.compile()

    with pytest.raises(RuntimeError, match="真实节点异常"):
        await run_ticket_agent(
            graph,
            "你好",
            ticket_agent_context,
            run_id=run_id,
            attempt=1,
            event_session_factory=TestSessionLocal,
        )

    events = _step_only(await _step_events(run_id))
    assert _types(events) == [
        (RunEventType.STEP_STARTED, "agent"),
        (RunEventType.STEP_FAILED, "agent"),
    ]
    # 使用安全错误信息，不暴露原始异常
    assert events[1][6] == "节点执行异常，Agent 本次执行已中止。"


async def test_f_and_g_cancel_keeps_started_step_and_events_visible(
    test_user, ticket_agent_context
):
    """测试 F/G：取消不伪造终态事件；STEP_STARTED 实时可见。

    工单长事务在取消后回滚，Step 事件短事务已经提交并被其他 Session 读取。
    """

    from tests.test_agent_runs import BlockingAfterTicketWrite

    run_id = await _create_run(test_user)
    await _claim_run()

    reached = asyncio.Event()
    graph = build_ticket_agent_graph(BlockingAfterTicketWrite(reached))

    async with TestSessionLocal() as ticket_db:
        context = TicketAgentContext(
            db=ticket_db,
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
        )
        task = asyncio.create_task(
            run_ticket_agent(
                graph,
                "创建工单",
                context,
                run_id=run_id,
                attempt=1,
                event_session_factory=TestSessionLocal,
            )
        )
        await asyncio.wait_for(reached.wait(), timeout=5)

        # G：不等待工单事务提交，另一个 Session 已经能读到 STEP_STARTED
        expected_full = [
            RunEventType.STEP_STARTED,
            RunEventType.STEP_COMPLETED,
            RunEventType.STEP_STARTED,
            RunEventType.STEP_COMPLETED,
            RunEventType.STEP_STARTED,
        ]
        async with TestSessionLocal() as other:
            events = await run_event_service.list_run_events(other, run_id)
            committed = [event.event_type for event in events][2:]
            # 已提交事件是确定性序列的前缀，且至少能看到第一条 STEP_STARTED
            assert committed
            assert committed == expected_full[: len(committed)]
            assert RunEventType.STEP_STARTED in committed
            assert RunEventType.STEP_FAILED not in committed

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    # 第十一章起工单写入在工具自己的事务里提交：
    # 取消只会终止 Agent 执行，不会回滚已经提交的业务副作用。
    async with TestSessionLocal() as db:
        tickets = (
            await db.scalars(
                select(Ticket).where(Ticket.tenant_id == test_user["tenant_id"])
            )
        ).all()
    assert len(tickets) == 1

    # 取消后不伪造 STEP_FAILED / STEP_COMPLETED：
    # 已提交事件仍是确定性序列的前缀（最后一个 agent Step 只有 started）。
    events = _step_only(await _step_events(run_id))
    types = _types(events)
    expected_full = [
        (RunEventType.STEP_STARTED, "agent"),
        (RunEventType.STEP_COMPLETED, "agent"),
        (RunEventType.STEP_STARTED, "tools"),
        (RunEventType.STEP_COMPLETED, "tools"),
        (RunEventType.STEP_STARTED, "agent"),
    ]
    assert types == expected_full[: len(types)]
    assert RunEventType.STEP_STARTED in [event_type for event_type, _ in types]
    assert RunEventType.STEP_FAILED not in [event_type for event_type, _ in types]


async def test_h_completed_run_rejects_late_step_event(test_user):
    """测试 H：Run 已 COMPLETED 后不允许写入迟到的 Step 事件。

    双 Session 竞态（Session 缓存过期）已由
    tests/test_run_events.py::test_step_event_rejected_when_session_has_stale_run_state
    覆盖，这里覆盖终态守卫。
    """

    run_id = await _create_run(test_user)
    await _claim_run()

    async with TestSessionLocal.begin() as db:
        row = await db.get(AgentRun, run_id)
        row.status = AgentRunStatus.COMPLETED
        await run_event_service.record_status_event(
            db, run_id, status=AgentRunStatus.COMPLETED, attempt=1
        )

    async with TestSessionLocal.begin() as db:
        result = await run_event_service.record_step_event(
            db,
            run_id,
            event_type=RunEventType.STEP_STARTED,
            attempt=1,
            step_id=uuid4(),
            step_name="agent",
        )
    assert result is None

    async with TestSessionLocal() as db:
        events = await run_event_service.list_run_events(db, run_id)
        assert not any(
            event.event_type != RunEventType.STATUS_CHANGED for event in events
        )


async def test_k_persistence_failure_propagates(
    monkeypatch, test_user, ticket_agent_context
):
    """测试 K：事件持久化失败时异常传播，不伪造成功。"""

    run_id = await _create_run(test_user)
    await _claim_run()

    import app.agents.ticket_agent.application as application

    async def failing(*args, **kwargs):
        raise RuntimeError("事件库写入失败")

    monkeypatch.setattr(application, "_persist_step_event", failing)

    graph = build_ticket_agent_graph(FakeChatModel([AIMessage(content="回答")]))
    with pytest.raises(RuntimeError, match="事件库写入失败"):
        await run_ticket_agent(
            graph,
            "你好",
            ticket_agent_context,
            run_id=run_id,
            attempt=1,
            event_session_factory=TestSessionLocal,
        )

    # 没有伪造事件持久化成功：数据库中没有任何 Step 事件。
    events = await _step_events(run_id)
    assert [event[1] for event in events] == [
        RunEventType.STATUS_CHANGED,
        RunEventType.STATUS_CHANGED,
    ]


async def test_l_plain_chat_uses_ainvoke_without_events(ticket_agent_context):
    """测试 L：run_id=None 走原有 ainvoke 路径，不触发事件采集。"""

    fake_graph = AsyncMock()
    fake_graph.ainvoke.return_value = {
        "messages": [HumanMessage(content="你好")],
        "intent": None,
        "ticket_id": None,
        "task_status": "completed",
        "error": None,
    }
    fake_graph.astream_events = AsyncMock(
        side_effect=AssertionError("普通聊天不应调用 astream_events")
    )

    result = await run_ticket_agent(graph=fake_graph, message="你好", context=ticket_agent_context)

    fake_graph.ainvoke.assert_awaited_once()
    fake_graph.astream_events.assert_not_called()
    assert result == fake_graph.ainvoke.return_value


async def test_missing_event_session_factory_raises(test_user, ticket_agent_context):
    """run_id 不为 None 但缺少事件 Session 工厂时，明确报错。"""

    run_id = await _create_run(test_user)
    graph = build_ticket_agent_graph(FakeChatModel([AIMessage(content="回答")]))
    with pytest.raises(ValueError, match="attempt 和 event_session_factory"):
        await run_ticket_agent(
            graph,
            "你好",
            ticket_agent_context,
            run_id=run_id,
        )

async def test_stale_attempt_step_event_rejected_after_retry(
    client, test_user, ticket_agent_context
):
    """审查修复回归：迟到 Step 事件必须使用执行开始时的 attempt 快照。

    第一次执行持有 attempt=1 并失败；重试后 attempt=2。
    用 attempt=1 模拟迟到 Step 事件：Service 必须拒绝，
    不得把旧事件写成 attempt=2；attempt=2 的正常事件仍可写入。
    """

    from app.models.run_event import RunEventType as RET

    run_id = await _create_run(test_user)
    first_claim = await _claim_run()
    first_attempt = first_claim.attempt
    assert first_attempt == 1

    # 第一次执行：模型异常，agent 记 STEP_FAILED，error 节点正常结束。
    failing = build_ticket_agent_graph(FakeChatModel([RuntimeError("模型挂了")]))
    state = await run_ticket_agent(
        failing,
        "查询工单",
        ticket_agent_context,
        run_id=run_id,
        attempt=first_attempt,
        event_session_factory=TestSessionLocal,
    )
    assert state["task_status"] == "failed"

    # 模拟 Worker 的失败写回：Run 标记 FAILED 并记录状态事件。
    async with TestSessionLocal.begin() as db:
        row = await db.get(AgentRun, run_id)
        row.status = AgentRunStatus.FAILED
        await run_event_service.record_status_event(
            db,
            run_id,
            status=AgentRunStatus.FAILED,
            attempt=first_attempt,
            error="模型挂了",
        )

    # 重试并重新领取：attempt=2。
    retry = await client.post(
        f"/api/v1/agent/runs/{run_id}/retry",
        headers={"Authorization": _auth_header(test_user)},
        json={"attempt": 1},
    )
    assert retry.status_code == 202
    second_claim = await _claim_run()
    assert second_claim.attempt == 2

    # 迟到 Step 事件（attempt=1）：Service 拒绝，不写入。
    async with TestSessionLocal.begin() as db:
        rejected = await run_event_service.record_step_event(
            db,
            run_id,
            event_type=RET.STEP_STARTED,
            attempt=first_attempt,
            step_id=uuid4(),
            step_name="agent",
        )
    assert rejected is None

    # attempt=2 的正常事件仍可写入。
    step_id = uuid4()
    async with TestSessionLocal.begin() as db:
        accepted = await run_event_service.record_step_event(
            db,
            run_id,
            event_type=RET.STEP_STARTED,
            attempt=second_claim.attempt,
            step_id=step_id,
            step_name="agent",
        )
    assert accepted is not None
    assert accepted.attempt == 2
    assert accepted.step_id == step_id

    # 第一次执行的 Step 事件仍是 attempt=1，没有被改写成 attempt=2。
    async with TestSessionLocal() as db:
        events = await run_event_service.list_run_events(db, run_id)
    first_round_steps = [
        event
        for event in events
        if event.event_type != RET.STATUS_CHANGED
        and event.seq < accepted.seq
    ]
    assert first_round_steps
    assert all(event.attempt == 1 for event in first_round_steps)
    assert all(event.attempt == 2 for event in events if event.seq >= accepted.seq)


def _auth_header(test_user):
    from app.core.security import create_access_token

    token = create_access_token(str(test_user["id"]), str(test_user["tenant_id"]))
    return f"Bearer {token}"
