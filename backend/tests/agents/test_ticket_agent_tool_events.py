"""10.4 Tool 事件采集：run_ticket_agent 的工具生命周期持久化验证。

真实 Graph 用 FakeChatModel 驱动，不调用真实模型；
边界场景用可控事件流（FakeEventGraph）构造，不依赖外部网络。
"""

import asyncio
import json
import logging
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import select

import app.agents.ticket_agent.application as application
from app.agents.ticket_agent.application import (
    BUSINESS_TOOL_NAMES,
    SAFE_TOOL_ERROR,
    ToolLifecycleError,
    run_ticket_agent,
)
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.models import Ticket
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.run_event import RunEventType
from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

_TOOL_EVENT_TYPES = (
    RunEventType.TOOL_STARTED,
    RunEventType.TOOL_COMPLETED,
    RunEventType.TOOL_FAILED,
)

TOOL_STATE = {
    "messages": [AIMessage(content="完成")],
    "intent": None,
    "ticket_id": None,
    "task_status": "completed",
    "error": None,
}


@pytest_asyncio.fixture
async def agent_context(test_user):
    """与既有 Step 事件测试一致的运行上下文。"""

    async with TestSessionLocal() as db:
        yield TicketAgentContext(
            db=db,
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
        )


async def _create_running_run(test_user, message="查询工单") -> UUID:
    """创建并领取一条 Run：RUNNING + attempt=1 + 两条状态事件。"""

    from app.services import agent_run_service, run_event_service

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
        run_id = UUID(str(run.id))

    async with TestSessionLocal.begin() as db:
        claimed = await agent_run_service.claim_next_run(db, 30)
        assert claimed is not None
        assert claimed.id == run_id
    return run_id


def _tool_events(events):
    """只保留 Tool 事件：(seq, event_type, tool_id, tool_name, success, error_type, error)。"""

    return [
        (event.seq, event.event_type, event.tool_id, event.tool_name, event.success, event.error_type, event.error)
        for event in events
        if event.event_type in _TOOL_EVENT_TYPES
    ]


async def _read_events(run_id: UUID):
    from app.services import run_event_service

    async with TestSessionLocal() as db:
        return await run_event_service.list_run_events(db, run_id)


def _tool_message(payload) -> ToolMessage:
    """模拟 LangChain 把工具返回值包装成 ToolMessage（content 为 JSON 字符串）。"""

    content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return ToolMessage(content=content, tool_call_id="call-1")


def _event(
    kind: str,
    name: str,
    run_id,
    *,
    node: str = "tools",
    output=None,
    error=None,
) -> dict:
    return {
        "event": kind,
        "name": name,
        "run_id": str(run_id),
        "parent_ids": [],
        "metadata": {"langgraph_node": node},
        "data": {"input": {}, "output": output, "error": error},
    }


def _root_end() -> dict:
    return {
        "event": "on_chain_end",
        "name": "LangGraph",
        "run_id": str(uuid4()),
        "metadata": {},
        "data": {"output": TOOL_STATE},
    }


class FakeEventGraph:
    """可控事件流：按顺序产出事件，最后按需抛出异常。"""

    def __init__(self, events, error=None):
        self.events = events
        self.error = error

    async def astream_events(self, *args, **kwargs):
        for event in self.events:
            yield event
        if self.error is not None:
            raise self.error


async def _run(graph, context, run_id, attempt=1):
    return await run_ticket_agent(
        graph,
        "查询工单",
        context,
        run_id=run_id,
        attempt=attempt,
        event_session_factory=TestSessionLocal,
    )


# ---------------------------------------------------------------------------
# 真实 Graph：start/end 配对与业务 success
# ---------------------------------------------------------------------------


async def test_real_graph_records_tool_lifecycle_with_success_true(
    test_user, agent_context
):
    """正常 Tool start/end：同一 tool_id 配对，success=true 从 ToolMessage 解析。"""

    run_id = await _create_running_run(test_user)
    call = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "tool-true",
                "name": "create_ticket_tool",
                "args": {"title": "Tool 事件测试工单", "description": "合成测试输入"},
            }
        ],
    )
    graph = build_ticket_agent_graph(
        FakeChatModel([call, AIMessage(content="工单已创建。")])
    )

    state = await _run(graph, agent_context, run_id)
    assert state["task_status"] == "completed"

    events = await _read_events(run_id)
    tool_events = _tool_events(events)
    assert [(event[1], event[3]) for event in tool_events] == [
        (RunEventType.TOOL_STARTED, "create_ticket_tool"),
        (RunEventType.TOOL_COMPLETED, "create_ticket_tool"),
    ]
    started, completed = tool_events
    assert isinstance(started[2], UUID)
    assert started[2] == completed[2]
    assert started[4] is None  # started 不带 success
    assert completed[4] is True
    # Tool 事件与 Step/状态事件共享同一序列，seq 连续且不重复
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    # 不保存工具输入输出
    assert all(event.error is None for event in events if event.event_type != RunEventType.STEP_FAILED)

    async with TestSessionLocal() as db:
        tickets = (
            await db.scalars(
                select(Ticket).where(Ticket.tenant_id == test_user["tenant_id"])
            )
        ).all()
    assert len(tickets) == 1


async def test_real_graph_tool_business_failure_records_success_false(
    test_user, agent_context
):
    """业务失败（工具正常返回 success=false）仍然产生 TOOL_COMPLETED + success=false。"""

    run_id = await _create_running_run(test_user)
    call = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "tool-false",
                "name": "get_ticket_tool",
                "args": {"ticket_id": str(uuid4())},
            }
        ],
    )
    graph = build_ticket_agent_graph(
        FakeChatModel([call, AIMessage(content="该工单不存在。")])
    )

    state = await _run(graph, agent_context, run_id)
    assert state["task_status"] == "completed"

    tool_events = _tool_events(await _read_events(run_id))
    assert [event[1] for event in tool_events] == [
        RunEventType.TOOL_STARTED,
        RunEventType.TOOL_COMPLETED,
    ]
    assert tool_events[1][4] is False
    assert tool_events[1][5] is None


# ---------------------------------------------------------------------------
# success 三态与非法输出
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"success": True}, True),
        ({"success": False}, False),
        ({"result": "没有 success 字段"}, None),
        ({"success": "true"}, None),
        ({"success": None}, None),
        ("not-json", None),
        ([1, 2, 3], None),
    ],
    ids=["true", "false", "missing", "non-bool", "null", "not-json", "list-json"],
)
async def test_tool_success_parsing_variants(
    test_user, agent_context, payload, expected
):
    """success 三态：bool 保存原值，结构不符合预期保存 NULL 且不改判 TOOL_FAILED。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", tool_id),
            _event("on_tool_end", "get_ticket_tool", tool_id, output=_tool_message(payload)),
            _root_end(),
        ]
    )

    await _run(graph, agent_context, run_id)

    tool_events = _tool_events(await _read_events(run_id))
    assert [event[1] for event in tool_events] == [
        RunEventType.TOOL_STARTED,
        RunEventType.TOOL_COMPLETED,
    ]
    assert tool_events[1][4] is expected
    assert tool_events[1][5] is None


async def test_tool_end_without_output_records_unknown_success(
    test_user, agent_context
):
    """data.output 缺失时 success 为 NULL，不伪造业务结果。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", tool_id),
            _event("on_tool_end", "get_ticket_tool", tool_id, output=None),
            _root_end(),
        ]
    )

    await _run(graph, agent_context, run_id)

    completed = _tool_events(await _read_events(run_id))[1]
    assert completed[4] is None


# ---------------------------------------------------------------------------
# 并发与交错
# ---------------------------------------------------------------------------


async def test_same_name_tools_run_concurrently_with_distinct_tool_ids(
    test_user, agent_context
):
    """同名 Tool 并发：按 tool_id 配对，结束顺序与开始顺序相反也能正确匹配。"""

    run_id = await _create_running_run(test_user)
    first, second = uuid4(), uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", first),
            _event("on_tool_start", "get_ticket_tool", second),
            _event("on_tool_end", "get_ticket_tool", second, output=_tool_message({"success": False})),
            _event("on_tool_end", "get_ticket_tool", first, output=_tool_message({"success": True})),
            _root_end(),
        ]
    )

    await _run(graph, agent_context, run_id)

    tool_events = _tool_events(await _read_events(run_id))
    started_ids = [event[2] for event in tool_events if event[1] == RunEventType.TOOL_STARTED]
    assert started_ids == [first, second]
    completed = {
        event[2]: event[4]
        for event in tool_events
        if event[1] == RunEventType.TOOL_COMPLETED
    }
    assert completed == {first: True, second: False}
    # 两次调用没有被合并成同一次
    assert len(tool_events) == 4


async def test_interleaved_multiple_tools_pair_by_tool_id(test_user, agent_context):
    """多 Tool start/end 交错：每个 tool_id 各自配对，互不干扰。"""

    run_id = await _create_running_run(test_user)
    create_id, list_id = uuid4(), uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "create_ticket_tool", create_id),
            _event("on_tool_start", "list_tickets_tool", list_id),
            _event("on_tool_end", "list_tickets_tool", list_id, output=_tool_message({"success": True})),
            _event("on_tool_end", "create_ticket_tool", create_id, output=_tool_message({"success": True})),
            _root_end(),
        ]
    )

    await _run(graph, agent_context, run_id)

    tool_events = _tool_events(await _read_events(run_id))
    assert [(event[1], event[2], event[3]) for event in tool_events] == [
        (RunEventType.TOOL_STARTED, create_id, "create_ticket_tool"),
        (RunEventType.TOOL_STARTED, list_id, "list_tickets_tool"),
        (RunEventType.TOOL_COMPLETED, list_id, "list_tickets_tool"),
        (RunEventType.TOOL_COMPLETED, create_id, "create_ticket_tool"),
    ]


# ---------------------------------------------------------------------------
# 过滤
# ---------------------------------------------------------------------------


async def test_non_business_tool_is_ignored(test_user, agent_context):
    """非业务 Runnable 不产生 Tool 业务事件。"""

    run_id = await _create_running_run(test_user)
    other = uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "retrieve_docs", other),
            _event("on_tool_end", "retrieve_docs", other, output=_tool_message({"success": True})),
            _root_end(),
        ]
    )

    await _run(graph, agent_context, run_id)
    assert _tool_events(await _read_events(run_id)) == []


async def test_tool_event_without_matching_metadata_is_ignored(
    test_user, agent_context
):
    """业务工具名但 metadata.langgraph_node 不是 tools：不记录。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", tool_id, node="agent"),
            _event("on_tool_end", "get_ticket_tool", tool_id, node=None, output=_tool_message({"success": True})),
            _root_end(),
        ]
    )

    await _run(graph, agent_context, run_id)
    assert _tool_events(await _read_events(run_id)) == []


async def test_business_tool_names_derive_from_real_tools():
    """白名单必须来自真实工具列表，不能是手抄副本。"""

    from app.agents.ticket_agent.tools import ALL_TOOLS
    from app.agents.ticket_agent.tools.ticket_tools import TICKET_TOOLS

    assert BUSINESS_TOOL_NAMES == frozenset(tool.name for tool in ALL_TOOLS)
    # 工单工具仍然全部在白名单内，新增工具不影响既有行为
    assert {tool.name for tool in TICKET_TOOLS} <= BUSINESS_TOOL_NAMES
    assert "create_ticket_tool" in BUSINESS_TOOL_NAMES


# ---------------------------------------------------------------------------
# 协议错误
# ---------------------------------------------------------------------------


async def test_invalid_run_id_raises_protocol_error(test_user, agent_context):
    """run_id 不是合法 UUID：作为协议错误抛出，不生成随机 ID。"""

    run_id = await _create_running_run(test_user)
    event = _event("on_tool_start", "get_ticket_tool", "not-a-uuid")
    graph = FakeEventGraph([event, _root_end()])

    with pytest.raises(ToolLifecycleError, match="run_id"):
        await _run(graph, agent_context, run_id)
    assert _tool_events(await _read_events(run_id)) == []


async def test_end_without_start_raises_protocol_error(test_user, agent_context):
    """end 找不到对应 start：协议错误，不写入任何 Tool 事件。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_end", "get_ticket_tool", tool_id, output=_tool_message({"success": True})),
            _root_end(),
        ]
    )

    with pytest.raises(ToolLifecycleError, match="没有对应的开始事件"):
        await _run(graph, agent_context, run_id)
    assert _tool_events(await _read_events(run_id)) == []


async def test_end_name_mismatch_raises_protocol_error(test_user, agent_context):
    """end 的 tool_name 与 start 不一致：协议错误，started 已提交但没有 completed。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", tool_id),
            _event("on_tool_end", "list_tickets_tool", tool_id, output=_tool_message({"success": True})),
            _root_end(),
        ]
    )

    with pytest.raises(ToolLifecycleError, match="不一致"):
        await _run(graph, agent_context, run_id)

    tool_events = _tool_events(await _read_events(run_id))
    assert [event[1] for event in tool_events] == [RunEventType.TOOL_STARTED]


async def test_duplicate_start_raises_protocol_error(test_user, agent_context):
    """同一 tool_id 重复 start：协议错误。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", tool_id),
            _event("on_tool_start", "get_ticket_tool", tool_id),
            _root_end(),
        ]
    )

    with pytest.raises(ToolLifecycleError, match="重复开始"):
        await _run(graph, agent_context, run_id)

    assert [event[1] for event in _tool_events(await _read_events(run_id))] == [
        RunEventType.TOOL_STARTED
    ]


# ---------------------------------------------------------------------------
# 工具异常
# ---------------------------------------------------------------------------


async def test_tool_error_records_failed_and_propagates(
    test_user, agent_context
):
    """on_tool_error：立即写 TOOL_FAILED（安全 error_type），原始异常继续传播。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()
    original = ValueError("customer_secret=13800000000")
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", tool_id),
            _event("on_tool_error", "get_ticket_tool", tool_id, error=original),
        ],
        error=original,
    )

    with pytest.raises(ValueError, match="customer_secret"):
        await _run(graph, agent_context, run_id)

    tool_events = _tool_events(await _read_events(run_id))
    assert [event[1] for event in tool_events] == [
        RunEventType.TOOL_STARTED,
        RunEventType.TOOL_FAILED,
    ]
    failed = tool_events[1]
    assert failed[2] == tool_id
    assert failed[3] == "get_ticket_tool"
    assert failed[4] is None  # TOOL_FAILED 不带 success
    assert failed[5] == "ValueError"
    # error 字段是安全文案，不包含异常原文里的敏感内容
    assert failed[6].startswith(SAFE_TOOL_ERROR)
    assert "customer_secret" not in failed[6]
    assert "13800000000" not in failed[6]


async def test_tool_error_with_string_payload_is_sanitized(
    test_user, agent_context
):
    """data.error 是字符串时只接受安全的类型名，否则回退为固定类型。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", tool_id),
            _event(
                "on_tool_error",
                "get_ticket_tool",
                tool_id,
                error="secret token=abc123",
            ),
        ],
        error=RuntimeError("boom"),
    )

    with pytest.raises(RuntimeError, match="boom"):
        await _run(graph, agent_context, run_id)

    failed = _tool_events(await _read_events(run_id))[1]
    assert failed[5] == "ToolExecutionError"
    assert "secret" not in (failed[6] or "")


async def test_tool_error_does_not_fabricate_completed(test_user, agent_context):
    """工具异常后不补 TOOL_COMPLETED；Run 失败由原有流程记录。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", tool_id),
            _event("on_tool_error", "get_ticket_tool", tool_id, error=RuntimeError("x")),
        ],
        error=RuntimeError("x"),
    )

    with pytest.raises(RuntimeError):
        await _run(graph, agent_context, run_id)

    types = [event[1] for event in _tool_events(await _read_events(run_id))]
    assert RunEventType.TOOL_COMPLETED not in types


# ---------------------------------------------------------------------------
# 持久化失败、生命周期不完整、取消、守卫
# ---------------------------------------------------------------------------


async def test_tool_event_persistence_failure_propagates(
    monkeypatch, test_user, agent_context
):
    """Tool 事件持久化失败：异常向上传播，不伪造事件。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()

    async def failing(*args, **kwargs):
        raise RuntimeError("工具事件库写入失败")

    monkeypatch.setattr(application, "_persist_tool_event", failing)
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", tool_id),
            _root_end(),
        ]
    )

    with pytest.raises(RuntimeError, match="工具事件库写入失败"):
        await _run(graph, agent_context, run_id)
    assert _tool_events(await _read_events(run_id)) == []


async def test_incomplete_tool_lifecycle_logs_without_fabricating_events(
    test_user, agent_context, caplog
):
    """事件流结束时 active_tools 非空：只记日志，不伪造 TOOL_COMPLETED/FAILED。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", tool_id),
            _root_end(),
        ]
    )

    with caplog.at_level(logging.WARNING):
        await _run(graph, agent_context, run_id)

    assert "Tool 生命周期不完整" in caplog.text
    tool_events = _tool_events(await _read_events(run_id))
    # 只有已提交的 TOOL_STARTED，没有伪造的终结事件
    assert [(event[1], event[2], event[3]) for event in tool_events] == [
        (RunEventType.TOOL_STARTED, tool_id, "get_ticket_tool")
    ]


async def test_cancelled_error_propagates_without_terminal_tool_event(
    test_user, agent_context
):
    """取消：不伪造终态 Tool 事件，CancelledError 继续传播。"""

    run_id = await _create_running_run(test_user)
    tool_id = uuid4()
    graph = FakeEventGraph(
        [_event("on_tool_start", "get_ticket_tool", tool_id)],
        error=asyncio.CancelledError(),
    )

    with pytest.raises(asyncio.CancelledError):
        await _run(graph, agent_context, run_id)

    assert [event[1] for event in _tool_events(await _read_events(run_id))] == [
        RunEventType.TOOL_STARTED
    ]


async def test_stale_attempt_tool_events_are_rejected(test_user, agent_context):
    """旧 attempt 的 Tool 事件被守卫拒绝，但不影响执行本身。"""

    run_id = await _create_running_run(test_user)  # 当前 attempt=1
    tool_id = uuid4()
    graph = FakeEventGraph(
        [
            _event("on_tool_start", "get_ticket_tool", tool_id),
            _event("on_tool_end", "get_ticket_tool", tool_id, output=_tool_message({"success": True})),
            _root_end(),
        ]
    )

    state = await _run(graph, agent_context, run_id, attempt=99)
    assert state == TOOL_STATE
    assert _tool_events(await _read_events(run_id)) == []


async def test_plain_chat_path_still_uses_ainvoke():
    """run_id=None 的普通聊天路径不采集 Tool 事件（回归）。"""

    from unittest.mock import AsyncMock

    fake_graph = AsyncMock()
    fake_graph.ainvoke.return_value = TOOL_STATE
    fake_graph.astream_events = AsyncMock(
        side_effect=AssertionError("普通聊天不应调用 astream_events")
    )

    result = await run_ticket_agent(
        graph=fake_graph,
        message="你好",
        context=None,
    )

    fake_graph.ainvoke.assert_awaited_once()
    fake_graph.astream_events.assert_not_called()
    assert result == TOOL_STATE
