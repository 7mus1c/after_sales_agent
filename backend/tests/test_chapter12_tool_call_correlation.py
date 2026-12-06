"""第十二章收尾：Tool 并发调用的 tool_call_id ↔ tool_id 精确关联。

覆盖：
- 同一个 Tool 并发调用两次，执行顺序与开始顺序相反；
- ToolExecution 与 RunEvent 的 tool_id 一一对应；
- 相同工具在不同 Run 并发执行不串线；
- 不同 attempt 不串线；
- 业务失败路径的事件关联；
- ToolNode 注入的 tool_call_id 与工具事务取用的 tool_id 一致。
"""

import asyncio
from collections import defaultdict

import pytest
from sqlalchemy import select

import app.agents.ticket_agent.tools.ticket_tools as ticket_tools
from app.agents.ticket_agent import approval_gate
from app.agents.ticket_agent.application import run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.run_event import RunEvent, RunEventType
from app.models.tool_execution import ToolExecution, ToolExecutionStatus
from app.services import agent_run_service
from langchain_core.messages import AIMessage

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal


class _NoopLock:
    """后台 Run 使用独立短事务，不需要请求级 Session 锁。"""

    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc_info):
        return False


def _call(tool_call_id: str, title: str, description: str = "并发关联测试"):
    return {
        "id": tool_call_id,
        "name": "create_ticket_tool",
        "args": {
            "title": title,
            "description": description,
            "priority": "medium",
        },
        "type": "tool_call",
    }


async def _running_run(tenant_id, user_id, message="并发创建工单"):
    async with TestSessionLocal() as db:
        run = await agent_run_service.enqueue_run(db, tenant_id, user_id, message, None)
        run_id = run.id
        await db.commit()
    # 直接把 Run 置为 RUNNING，避免 claim_next_run 受测试库其它排队 Run 影响。
    async with TestSessionLocal.begin() as db:
        run = await db.get(AgentRun, run_id)
        run.status = AgentRunStatus.RUNNING
        run.attempt = 1
    async with TestSessionLocal() as db:
        attempt = (await db.get(AgentRun, run_id)).attempt
    return run_id, attempt


def _context(tenant_id, user_id, run_id, attempt):
    context = TicketAgentContext(
        tenant_id=tenant_id,
        user_id=user_id,
        run_id=run_id,
        attempt=attempt,
        session_factory=TestSessionLocal,
        approval_enabled=False,
    )
    # 本测试要制造真实并发，绕过串行化用的请求级 Session 锁。
    context.db_lock = _NoopLock()
    return context


def _graph_with(calls, final="已处理"):
    return build_ticket_agent_graph(
        FakeChatModel([AIMessage(content="", tool_calls=calls), AIMessage(content=final)])
    )


@pytest.fixture(autouse=True)
def allow_direct_tool_execution(monkeypatch):
    # 本测试关注调用关联，不进入人工审批暂停。
    monkeypatch.setattr(approval_gate, "HIGH_RISK_TOOLS", frozenset())


@pytest.fixture
def correlation_spy(monkeypatch):
    """同时记录事件流侧（register）与工具事务侧（claim）的关联结果。"""

    registered = {}
    claimed = {}
    original_register = TicketAgentContext.register_tool_call
    original_claim = TicketAgentContext.claim_tool_call
    original_wait = TicketAgentContext.wait_tool_call

    def register(self, tool_call_id, tool_id):
        registered[(str(self.run_id), tool_call_id)] = tool_id
        return original_register(self, tool_call_id, tool_id)

    def claim(self, tool_call_id):
        tool_id = original_claim(self, tool_call_id)
        claimed[(str(self.run_id), tool_call_id)] = tool_id
        return tool_id

    async def wait(self, tool_call_id, timeout):
        tool_id = await original_wait(self, tool_call_id, timeout)
        claimed[(str(self.run_id), tool_call_id)] = tool_id
        return tool_id

    monkeypatch.setattr(TicketAgentContext, "register_tool_call", register)
    monkeypatch.setattr(TicketAgentContext, "claim_tool_call", claim)
    monkeypatch.setattr(TicketAgentContext, "wait_tool_call", wait)
    return registered, claimed


@pytest.fixture
def reversed_execution(monkeypatch):
    """标题以 SLOW 开头的调用后执行，制造与开始顺序相反的执行顺序。"""

    original = ticket_tools.run_side_effect_tool

    async def delayed(context, **kwargs):
        title = str((kwargs.get("arguments") or {}).get("title", ""))
        if title.startswith("SLOW"):
            await asyncio.sleep(0.2)
        return await original(context, **kwargs)

    monkeypatch.setattr(ticket_tools, "run_side_effect_tool", delayed)


@pytest.fixture
def business_failure(monkeypatch):
    """标题以 BAD 开头的工单在业务层抛出 ValueError（走业务失败路径）。"""

    original = ticket_tools.ticket_service.create_ticket

    async def maybe_fail(*args, **kwargs):
        data = kwargs.get("data")
        if data is not None and data.title.startswith("BAD"):
            raise ValueError("工单标题非法")
        return await original(*args, **kwargs)

    monkeypatch.setattr(ticket_tools.ticket_service, "create_ticket", maybe_fail)


async def _tool_executions(run_id, attempt):
    async with TestSessionLocal() as db:
        return (
            await db.scalars(
                select(ToolExecution).where(
                    ToolExecution.run_id == run_id,
                    ToolExecution.attempt == attempt,
                )
            )
        ).all()


async def _run_events(run_id):
    async with TestSessionLocal() as db:
        return (
            await db.scalars(
                select(RunEvent)
                .where(RunEvent.run_id == run_id)
                .order_by(RunEvent.seq)
            )
        ).all()


def _events_by_tool(events, tool_id, event_type):
    return [
        event
        for event in events
        if event.tool_id == tool_id and event.event_type == event_type
    ]


async def test_same_tool_concurrent_calls_reversed_order_keep_identity(
    test_tenant, test_user, correlation_spy, reversed_execution
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    run_id, attempt = await _running_run(tenant_id, user_id)
    registered, claimed = correlation_spy

    slow = _call("corr-slow", "SLOW-工单")
    fast = _call("corr-fast", "FAST-工单")
    graph = _graph_with([slow, fast])
    await run_ticket_agent(
        graph,
        "并发创建两个工单",
        _context(tenant_id, user_id, run_id, attempt),
        run_id=run_id,
        attempt=attempt,
        event_session_factory=TestSessionLocal,
    )

    executions = {row.tool_call_id: row for row in await _tool_executions(run_id, attempt)}
    assert set(executions) == {"corr-slow", "corr-fast"}
    for tool_call_id, title in (("corr-slow", "SLOW-工单"), ("corr-fast", "FAST-工单")):
        row = executions[tool_call_id]
        assert row.status == ToolExecutionStatus.SUCCEEDED
        assert row.output_snapshot["ticket"]["title"] == title
    # 执行顺序确实与开始顺序相反：SLOW 后开始、先开始的是 SLOW，但 FAST 先完成。
    assert executions["corr-fast"].finished_at < executions["corr-slow"].finished_at

    key = (str(run_id), "corr-slow")
    assert registered[key] == claimed[key]
    slow_tool_id = registered[key]
    fast_tool_id = registered[(str(run_id), "corr-fast")]
    assert slow_tool_id != fast_tool_id

    events = await _run_events(run_id)
    for tool_call_id, tool_id in (
        ("corr-slow", slow_tool_id),
        ("corr-fast", fast_tool_id),
    ):
        started = _events_by_tool(events, tool_id, RunEventType.TOOL_STARTED)
        completed = _events_by_tool(events, tool_id, RunEventType.TOOL_COMPLETED)
        assert len(started) == 1 and len(completed) == 1
        assert started[0].attempt == attempt and completed[0].attempt == attempt
        assert completed[0].success is True
        # 工具事务写入的事件与 ToolExecution 共用同一个逻辑键。
        assert completed[0].logical_event_key == (
            f"tool:{run_id}:{attempt}:{tool_id}:tool_completed"
        )
    # 一一对应：两条终态事件分别属于各自的 tool_id，没有重复或缺失。
    completed_ids = {
        event.tool_id
        for event in events
        if event.event_type == RunEventType.TOOL_COMPLETED
    }
    assert completed_ids == {slow_tool_id, fast_tool_id}


async def test_same_tool_in_different_runs_does_not_cross(
    test_tenant, test_user, correlation_spy, reversed_execution
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    first_run, first_attempt = await _running_run(tenant_id, user_id, "Run A")
    second_run, second_attempt = await _running_run(tenant_id, user_id, "Run B")
    registered, claimed = correlation_spy

    calls = [_call("run-call-1", "SLOW-A"), _call("run-call-2", "FAST-A")]
    graph_a = _graph_with(calls)
    graph_b = _graph_with(calls)

    await asyncio.gather(
        run_ticket_agent(
            graph_a,
            "并发 Run A",
            _context(tenant_id, user_id, first_run, first_attempt),
            run_id=first_run,
            attempt=first_attempt,
            event_session_factory=TestSessionLocal,
        ),
        run_ticket_agent(
            graph_b,
            "并发 Run B",
            _context(tenant_id, user_id, second_run, second_attempt),
            run_id=second_run,
            attempt=second_attempt,
            event_session_factory=TestSessionLocal,
        ),
    )

    tool_ids_a = {
        registered[(str(first_run), "run-call-1")],
        registered[(str(first_run), "run-call-2")],
    }
    tool_ids_b = {
        registered[(str(second_run), "run-call-1")],
        registered[(str(second_run), "run-call-2")],
    }
    assert len(tool_ids_a) == 2 and len(tool_ids_b) == 2
    assert tool_ids_a.isdisjoint(tool_ids_b)
    for run_id, tool_ids in ((first_run, tool_ids_a), (second_run, tool_ids_b)):
        assert claimed[(str(run_id), "run-call-1")] in tool_ids
        assert claimed[(str(run_id), "run-call-2")] in tool_ids

    events_a = await _run_events(first_run)
    events_b = await _run_events(second_run)
    assert {event.tool_id for event in events_a} & tool_ids_b == set()
    assert {event.tool_id for event in events_b} & tool_ids_a == set()
    for events, tool_ids in ((events_a, tool_ids_a), (events_b, tool_ids_b)):
        completed = [
            event for event in events if event.event_type == RunEventType.TOOL_COMPLETED
        ]
        assert len(completed) == 2
        assert {event.tool_id for event in completed} == tool_ids


async def test_same_tool_across_attempts_does_not_cross(
    test_tenant, test_user, correlation_spy
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    run_id, attempt = await _running_run(tenant_id, user_id, "Attempt 隔离")
    registered, claimed = correlation_spy
    calls = [_call("attempt-call-1", "第一次"), _call("attempt-call-2", "第一次B")]

    graph = _graph_with(calls)
    await run_ticket_agent(
        graph,
        "attempt 1",
        _context(tenant_id, user_id, run_id, attempt),
        run_id=run_id,
        attempt=attempt,
        event_session_factory=TestSessionLocal,
    )
    first_ids = {
        registered[(str(run_id), "attempt-call-1")],
        registered[(str(run_id), "attempt-call-2")],
    }

    # 模拟重试：同一个 Run 进入 attempt 2。
    async with TestSessionLocal.begin() as db:
        run = await db.get(AgentRun, run_id)
        run.status = AgentRunStatus.RUNNING
        run.attempt = 2

    await run_ticket_agent(
        _graph_with(calls),
        "attempt 2",
        _context(tenant_id, user_id, run_id, 2),
        run_id=run_id,
        attempt=2,
        event_session_factory=TestSessionLocal,
    )

    second_ids = {
        registered[(str(run_id), "attempt-call-1")],
        registered[(str(run_id), "attempt-call-2")],
    }
    assert first_ids.isdisjoint(second_ids)

    events = await _run_events(run_id)
    by_attempt = defaultdict(set)
    for event in events:
        if event.event_type == RunEventType.TOOL_COMPLETED:
            by_attempt[event.attempt].add(event.tool_id)
    assert by_attempt[1] == first_ids
    assert by_attempt[2] == second_ids

    executions = await _tool_executions(run_id, 2)
    assert {row.tool_call_id for row in executions} == {
        "attempt-call-1",
        "attempt-call-2",
    }
    for row in executions:
        assert row.output_snapshot["success"] is True


async def test_failed_tool_call_keeps_correct_correlation(
    test_tenant, test_user, correlation_spy, reversed_execution, business_failure
):
    tenant_id, user_id = test_tenant["id"], test_user["id"]
    run_id, attempt = await _running_run(tenant_id, user_id, "失败关联")
    registered, claimed = correlation_spy

    invalid = _call("corr-bad", "BAD-工单")
    valid = _call("corr-good", "SLOW-成功")
    graph = _graph_with([invalid, valid])
    await run_ticket_agent(
        graph,
        "一个失败一个成功",
        _context(tenant_id, user_id, run_id, attempt),
        run_id=run_id,
        attempt=attempt,
        event_session_factory=TestSessionLocal,
    )

    executions = {row.tool_call_id: row for row in await _tool_executions(run_id, attempt)}
    assert executions["corr-bad"].status == ToolExecutionStatus.FAILED
    assert executions["corr-bad"].output_snapshot["success"] is False
    assert executions["corr-good"].status == ToolExecutionStatus.SUCCEEDED

    bad_tool_id = registered[(str(run_id), "corr-bad")]
    assert claimed[(str(run_id), "corr-bad")] == bad_tool_id
    good_tool_id = registered[(str(run_id), "corr-good")]
    assert claimed[(str(run_id), "corr-good")] == good_tool_id
    assert bad_tool_id != good_tool_id

    events = await _run_events(run_id)
    bad_completed = _events_by_tool(events, bad_tool_id, RunEventType.TOOL_COMPLETED)
    good_completed = _events_by_tool(events, good_tool_id, RunEventType.TOOL_COMPLETED)
    assert len(bad_completed) == 1 and bad_completed[0].success is False
    assert len(good_completed) == 1 and good_completed[0].success is True
    assert len(_events_by_tool(events, bad_tool_id, RunEventType.TOOL_STARTED)) == 1
    assert len(_events_by_tool(events, good_tool_id, RunEventType.TOOL_STARTED)) == 1
