"""8.18 LangSmith 调用树：真实父子关系、Metadata 与上下文传播测试。

这些测试使用 LangSmith 的本地 RunTree（enabled="local"）捕获真实
LangChain / LangGraph 调用树，不依赖网络，也不伪造 parent_run_id。
"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import langsmith as ls
import pytest
from langchain_core.messages import AIMessage
from langsmith.run_trees import RunTree

from app.agents.complaint_triage.supervisor import run_complaint_triage
from app.agents.ticket_agent.application import run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.mcp import logistics_tool
from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.test_chapter18_complaint_triage import (
    ScriptedModel,
    _draft_call,
    _structured_handoff,
    _task_call,
)

COMPLEX_MESSAGE = "商品破损，已经投诉三次，一直没人处理，我要维权"
SIMPLE_MESSAGE = "退货政策是什么"


@pytest.fixture(autouse=True)
def _offline_langsmith(monkeypatch: pytest.MonkeyPatch) -> None:
    """本地 RunTree 只校验结构，绝不向外部 LangSmith 上传测试数据。"""

    monkeypatch.setattr(RunTree, "post", lambda self, *args, **kwargs: None)
    monkeypatch.setattr(RunTree, "patch", lambda self, *args, **kwargs: None)


def _walk(run: RunTree, depth: int = 0) -> list[tuple[int, RunTree]]:
    nodes: list[tuple[int, RunTree]] = [(depth, run)]
    for child in run.child_runs:
        nodes.extend(_walk(child, depth + 1))
    return nodes


def _by_name(run: RunTree, name: str) -> list[RunTree]:
    return [item for _, item in _walk(run) if item.name == name]


def _path_to(run: RunTree, name: str, prefix: list[str] | None = None) -> list[str] | None:
    """返回 root → 目标节点的真实名称链；不存在时返回 None。"""

    path = [*(prefix or []), run.name]
    if run.name == name:
        return path
    for child in run.child_runs:
        found = _path_to(child, name, path)
        if found is not None:
            return found
    return None


def _scripted_models(order_id):
    policy_model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_after_sales_knowledge",
                        "args": {"query": "破损 换货 政策"},
                        "id": "kb-1",
                    }
                ],
            ),
            _structured_handoff(
                "policy_subagent", [], "知识库不可用，未取得可引用依据。"
            ),
        ]
    )
    logistics_model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "get_order_logistics",
                        "args": {"order_id": str(order_id)},
                        "id": "mcp-1",
                    }
                ],
            ),
            _structured_handoff(
                "logistics_subagent",
                [
                    {
                        "source_type": "order_logistics",
                        "source_id": str(order_id),
                        "order_id": str(order_id),
                        "content_summary": "模型编造",
                        "relevant_facts": ["编造"],
                    }
                ],
                "物流在途。",
            ),
        ]
    )
    supervisor_model = ScriptedModel(
        responses=[
            _task_call("t-policy", "policy_subagent", "调查政策"),
            _task_call("t-logistics", "logistics_subagent", f"查询 {order_id}"),
            _draft_call(status="partial"),
        ]
    )
    return supervisor_model, policy_model, logistics_model


def _fake_mcp(order_id):
    async def fake_call(**kwargs):
        return {
            "success": True,
            "source": {
                "server": "after-sales-logistics-mcp",
                "tool": "get_order_logistics",
                "order_id": str(kwargs["order_id"]),
            },
            "logistics": {
                "order_id": str(kwargs["order_id"]),
                "order_no": "SO-TRACE-1",
                "carrier": "SF",
                "tracking_no": "SF-TRACE-1",
                "status": "in_transit",
                "raw_status": "shipping",
                "status_recognized": True,
                "events": [],
            },
        }

    return fake_call


async def _run_full_trace(monkeypatch: pytest.MonkeyPatch):
    order_id = uuid4()
    monkeypatch.setattr(
        logistics_tool, "call_get_order_logistics", _fake_mcp(order_id)
    )
    supervisor_model, policy_model, logistics_model = _scripted_models(order_id)

    async def triage_runner(message, context, model=None):
        return await run_complaint_triage(
            message,
            context,
            model=supervisor_model,
            policy_model=policy_model,
            logistics_model=logistics_model,
        )

    graph = build_ticket_agent_graph(FakeChatModel([AIMessage(content="已受理投诉。")]))
    context = TicketAgentContext(
        tenant_id=uuid4(), user_id=uuid4(), run_id=uuid4(), attempt=2
    )
    root = ls.RunTree(
        name="ticket_agent_run", run_type="chain", inputs={}, project_name="test"
    )
    with ls.tracing_context(parent=root, enabled="local"):
        state = await run_ticket_agent(
            graph,
            COMPLEX_MESSAGE,
            context,
            triage_runner=triage_runner,
        )
    return root, state


async def test_ticket_agent_trace_is_single_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一次 Run 只产生一个根 Trace，Supervisor 与原图都是它的子节点。"""

    root, state = await _run_full_trace(monkeypatch)

    assert state["task_status"] == "completed"
    assert [child.name for child in root.child_runs] == ["ticket_agent"]

    ticket_agent = root.child_runs[0]
    child_names = [child.name for child in ticket_agent.child_runs]
    assert "complaint_triage_supervisor" in child_names
    assert "complaint_triage_aggregation" in child_names
    # 原 Ticket Agent 图仍然是同一条 Trace 的子节点，而非另一个根。
    assert any(
        "langgraph" in name.lower() or "ticket" in name.lower()
        for name in child_names
    )


async def test_subagent_trees_are_nested_and_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个 Subagent 子树挂在同一个 Supervisor 下，工具调用不串线。"""

    root, _ = await _run_full_trace(monkeypatch)

    supervisor = _by_name(root, "complaint_triage_supervisor")
    assert len(supervisor) == 1
    supervisor = supervisor[0]
    policy = _by_name(root, "policy_subagent")
    logistics = _by_name(root, "logistics_subagent")
    assert len(policy) == 1 and len(logistics) == 1

    # 真实父子关系：Deep Agents 通过 task 工具拉起子 Agent，
    # 两个子 Agent 必须处在同一个 Supervisor 子树内。
    policy_path = _path_to(root, "policy_subagent")
    logistics_path = _path_to(root, "logistics_subagent")
    assert policy_path is not None and logistics_path is not None
    assert "complaint_triage_supervisor" in policy_path
    assert "complaint_triage_supervisor" in logistics_path
    assert "task" in policy_path and "task" in logistics_path
    supervisor_index = policy_path.index("complaint_triage_supervisor")
    assert policy_path[: supervisor_index + 1] == logistics_path[
        : supervisor_index + 1
    ]

    # 知识库工具只在 Policy 子树；MCP 物流工具只在 Logistics 子树。
    all_knowledge = _by_name(root, "search_after_sales_knowledge")
    all_mcp = _by_name(root, "get_order_logistics")
    assert all_knowledge
    assert all_mcp
    assert {id(run) for run in all_knowledge} == {
        id(run) for run in _by_name(policy[0], "search_after_sales_knowledge")
    }
    assert {id(run) for run in all_mcp} == {
        id(run) for run in _by_name(logistics[0], "get_order_logistics")
    }

    knowledge_path = _path_to(root, "search_after_sales_knowledge")
    mcp_path = _path_to(root, "get_order_logistics")
    assert knowledge_path is not None and mcp_path is not None
    assert "policy_subagent" in knowledge_path
    assert "logistics_subagent" not in knowledge_path
    assert "logistics_subagent" in mcp_path
    assert "policy_subagent" not in mcp_path


async def test_trace_metadata_identifies_run_attempt_architecture_and_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Trace Metadata 能识别 Run / Attempt / 架构 / 组件 / task_id，且不含密钥。"""

    root, _ = await _run_full_trace(monkeypatch)
    ticket_agent = root.child_runs[0]
    supervisor = _by_name(root, "complaint_triage_supervisor")[0]
    aggregation = _by_name(root, "complaint_triage_aggregation")[0]

    assert ticket_agent.metadata["architecture"] == "multi_agent"
    assert ticket_agent.metadata["agent_name"] == "ticket_agent"
    assert ticket_agent.metadata["protocol_version"]
    assert supervisor.metadata["agent_name"] == "complaint_triage_supervisor"
    assert supervisor.metadata["architecture"] == "multi_agent"
    # 直接调用研判时 context 已带 Run/Attempt，Supervisor Metadata 必须可识别。
    assert supervisor.metadata["agent_run_id"]
    assert supervisor.metadata["agent_attempt"] == 2

    assert aggregation.metadata["task_ids"] == [
        "t-policy_subagent",
        "t-logistics_subagent",
    ]
    assert {
        item["agent_name"] for item in aggregation.metadata["handoffs"]
    } == {"policy_subagent", "logistics_subagent"}

    text = json.dumps(
        [run.metadata for _, run in _walk(root)], ensure_ascii=False
    ).lower()
    for forbidden in ("secret", "password", "api_key", "authorization", "bearer"):
        assert forbidden not in text


async def test_single_agent_trace_has_no_triage_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通请求不进入多 Agent：Trace 中不能出现 Supervisor / Subagent。"""

    called: list[str] = []

    async def runner(message, context, model=None):
        called.append(message)
        return {"status": "succeeded"}

    graph = build_ticket_agent_graph(FakeChatModel([AIMessage(content="政策如下。")]))
    root = ls.RunTree(
        name="ticket_agent_run", run_type="chain", inputs={}, project_name="test"
    )
    with ls.tracing_context(parent=root, enabled="local"):
        state = await run_ticket_agent(
            graph,
            SIMPLE_MESSAGE,
            TicketAgentContext(tenant_id=uuid4(), user_id=uuid4()),
            triage_runner=runner,
        )

    assert state["task_status"] == "completed"
    assert called == []
    assert [child.name for child in root.child_runs] == ["ticket_agent"]
    names = [run.name for _, run in _walk(root)]
    assert "complaint_triage_supervisor" not in names
    assert "policy_subagent" not in names
    assert "logistics_subagent" not in names
    assert root.child_runs[0].metadata["architecture"] == "single_agent"


async def test_trace_context_propagates_into_worker_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker 形态（asyncio.create_task）下子任务仍归属同一条 Trace。"""

    async def runner(message, context, model=None):
        return {"status": "succeeded", "conclusion": "ok"}

    graph = build_ticket_agent_graph(FakeChatModel([AIMessage(content="已处理。")]))
    root = ls.RunTree(
        name="worker_run", run_type="chain", inputs={}, project_name="test"
    )
    with ls.tracing_context(parent=root, enabled="local"):
        task = asyncio.create_task(
            run_ticket_agent(
                graph,
                COMPLEX_MESSAGE,
                TicketAgentContext(tenant_id=uuid4(), user_id=uuid4()),
                triage_runner=runner,
            )
        )
        state = await task

    assert state["task_status"] == "completed"
    # 子任务没有脱离父上下文另起根 Trace。
    assert [child.name for child in root.child_runs] == ["ticket_agent"]


async def test_triage_failure_keeps_single_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """研判失败降级为单 Agent 时，Trace 仍是同一条根树。"""

    async def broken_runner(message, context, model=None):
        raise RuntimeError("supervisor down")

    graph = build_ticket_agent_graph(FakeChatModel([AIMessage(content="人工处理。")]))
    root = ls.RunTree(
        name="ticket_agent_run", run_type="chain", inputs={}, project_name="test"
    )
    with ls.tracing_context(parent=root, enabled="local"):
        state = await run_ticket_agent(
            graph,
            COMPLEX_MESSAGE,
            TicketAgentContext(tenant_id=uuid4(), user_id=uuid4()),
            triage_runner=broken_runner,
        )

    assert state["task_status"] == "completed"
    assert state["complaint_triage_status"] == "failed"
    assert [child.name for child in root.child_runs] == ["ticket_agent"]


async def test_supervisor_metadata_mentions_protocol_and_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """直接调用研判时，Supervisor Trace Metadata 仍带协议与模型版本。"""

    from app.agents.complaint_triage.supervisor import _trace_metadata

    context = TicketAgentContext(
        tenant_id=uuid4(), user_id=uuid4(), run_id=uuid4(), attempt=3
    )
    metadata = _trace_metadata(context, ScriptedModel())
    assert metadata["agent_name"] == "complaint_triage_supervisor"
    assert metadata["architecture"] == "multi_agent"
    assert metadata["agent_run_id"] == str(context.run_id)
    assert metadata["agent_attempt"] == 3
    assert metadata["protocol_version"]
    assert metadata["prompt_version"]
