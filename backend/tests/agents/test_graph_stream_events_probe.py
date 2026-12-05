"""8.12.4 探针：验证 LangGraph 1.2.24 `astream_events(version="v2")` 的节点事件。

本文件只做事件验证，不实现 Step 事件持久化，不修改生产代码。
使用 FakeChatModel 替代真实模型，通过 build_ticket_agent_graph() 构建
实际售后工单 Graph。
"""

import json

import pytest_asyncio
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.agents.ticket_agent.state import TicketAgentState
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal


@pytest_asyncio.fixture
async def ticket_agent_context(test_user):
    """与 tests/agents/ticket_agent/conftest.py 相同的上下文 fixture。

    ticket_agent_context 定义在子目录 conftest 中，本文件位于其作用域之外，
    因此按相同实现在本文件内声明（数据库 Session 由测试夹具管理）。
    """
    async with TestSessionLocal() as db:
        yield TicketAgentContext(
            db=db,
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
        )

# Graph 的业务节点集合：只有这些名字的 on_chain_start/on_chain_end
# 才能被视为业务 Step 事件；模型内部 Runnable（RunnableLambda、
# ChatPromptTemplate 等）的 name 不在此集合内。
BUSINESS_NODE_NAMES = {"agent", "tools", "complete", "error"}


def create_initial_state(message: str) -> TicketAgentState:
    return {
        "messages": [HumanMessage(content=message)],
        "intent": None,
        "ticket_id": None,
        "task_status": "pending",
        "error": None,
    }


def summarize(events):
    """按任务要求的字段输出事件摘要，供人工核对与统计。"""
    return [
        {
            "event": event.get("event"),
            "name": event.get("name"),
            "run_id": event.get("run_id"),
            "metadata": event.get("metadata"),
            "parent_ids": event.get("parent_ids"),
        }
        for event in events
    ]


def node_lifecycle_events(events, node_name):
    """提取指定节点的 on_chain_start / on_chain_end 事件。"""
    return [
        event
        for event in events
        if event.get("name") == node_name
        and event.get("event") in ("on_chain_start", "on_chain_end")
    ]


def print_events(title: str, events):
    print(f"\n===== {title} =====")
    for summary in summarize(events):
        print(json.dumps(summary, ensure_ascii=False, default=str))


async def test_a_normal_execution_captures_node_lifecycle(ticket_agent_context):
    """测试 A：正常执行。

    Fake Model 返回普通 AIMessage，路径为 START → agent → complete → END。
    """
    fake_model = FakeChatModel(responses=[AIMessage(content="您好，我可以帮您查询售后工单。")])
    graph = build_ticket_agent_graph(fake_model)

    events = [
        event
        async for event in graph.astream_events(
            create_initial_state("你好"),
            version="v2",
            context=ticket_agent_context,
            config={"recursion_limit": 20},
        )
    ]

    # 1./2. agent 节点的 on_chain_start / on_chain_end
    agent_events = node_lifecycle_events(events, "agent")
    agent_starts = [event for event in agent_events if event["event"] == "on_chain_start"]
    agent_ends = [event for event in agent_events if event["event"] == "on_chain_end"]
    assert len(agent_starts) == 1
    assert len(agent_ends) == 1

    # 3. complete 节点的开始和结束事件
    complete_events = node_lifecycle_events(events, "complete")
    complete_starts = [event for event in complete_events if event["event"] == "on_chain_start"]
    complete_ends = [event for event in complete_events if event["event"] == "on_chain_end"]
    assert len(complete_starts) == 1
    assert len(complete_ends) == 1

    # 4./5. 事件具有 metadata 和 run_id
    agent_start = agent_starts[0]
    assert isinstance(agent_start.get("metadata"), dict)
    assert agent_start.get("run_id")

    # 6. 开始和结束事件的 run_id 相同
    assert agent_start["run_id"] == agent_ends[0]["run_id"]
    assert complete_starts[0]["run_id"] == complete_ends[0]["run_id"]

    # 7. metadata["langgraph_node"] 的实际值
    assert agent_start["metadata"]["langgraph_node"] == "agent"
    assert complete_starts[0]["metadata"]["langgraph_node"] == "complete"

    # 8. 事件 name 的实际值
    assert agent_start["name"] == "agent"
    assert complete_starts[0]["name"] == "complete"

    # 记录真实输出样例，供方案核对
    print_events("A: agent 节点生命周期", agent_events)
    print_events("A: complete 节点生命周期", complete_events)

    # 正常路径不应出现 error 节点
    error_events = node_lifecycle_events(events, "error")
    assert error_events == []


async def test_b_agent_catches_exception_routes_to_error_node(ticket_agent_context):
    """测试 B：Agent 节点内部捕获异常。

    Fake Model 抛出异常；agent_node 捕获后返回 failed，
    Graph 路由到 error 节点。事件表现为 on_chain_end 而非 on_chain_error。
    """
    fake_model = FakeChatModel(responses=[RuntimeError("模拟模型服务不可用")])
    graph = build_ticket_agent_graph(fake_model)

    events = [
        event
        async for event in graph.astream_events(
            create_initial_state("查询工单"),
            version="v2",
            context=ticket_agent_context,
            config={"recursion_limit": 20},
        )
    ]

    # 3. agent 节点捕获异常后正常返回，事件是 on_chain_end 而非 on_chain_error
    agent_starts = [event for event in events if event["event"] == "on_chain_start" and event["name"] == "agent"]
    agent_ends = [event for event in events if event["event"] == "on_chain_end" and event["name"] == "agent"]
    assert len(agent_starts) == 1
    assert len(agent_ends) == 1
    agent_errors = [
        event
        for event in events
        if event.get("event") == "on_chain_error" and event.get("name") == "agent"
    ]
    assert agent_errors == []

    # 4. agent 节点输出包含 task_status="failed"
    output = agent_ends[0]["data"]["output"]
    assert output["task_status"] == "failed"

    # 2./5. error 节点开始和结束事件
    error_events = node_lifecycle_events(events, "error")
    error_starts = [event for event in error_events if event["event"] == "on_chain_start"]
    error_ends = [event for event in error_events if event["event"] == "on_chain_end"]
    assert len(error_starts) == 1
    assert len(error_ends) == 1
    assert error_starts[0]["run_id"] == error_ends[0]["run_id"]
    assert error_starts[0]["metadata"]["langgraph_node"] == "error"

    # 正常完成节点不应出现
    assert node_lifecycle_events(events, "complete") == []

    # 保留真实样例
    print_events("B: agent 节点（捕获异常后正常返回）", agent_starts + agent_ends)
    print_events("B: agent on_chain_end 输出", agent_ends)
    print_events("B: error 节点生命周期", error_events)


class _LoopState(TypedDict):
    count: int


async def test_c_run_id_identity_across_multiple_executions():
    """测试 C：节点执行实例身份。

    售后工单 Graph 的正常路径无法自然让同一节点执行多次，
    按任务要求另建最小化 StateGraph 验证 LangGraph 的执行实例身份。
    """
    def step_node(state: _LoopState):
        return {"count": state["count"] + 1}

    def should_continue(state: _LoopState):
        return "step" if state["count"] < 2 else END

    builder = StateGraph(_LoopState)
    builder.add_node("step", step_node)
    builder.add_edge(START, "step")
    builder.add_conditional_edges("step", should_continue, {"step": "step", END: END})
    graph = builder.compile()

    events = [
        event
        async for event in graph.astream_events({"count": 0}, version="v2")
    ]

    starts = [event for event in events if event["event"] == "on_chain_start" and event["name"] == "step"]
    ends = [event for event in events if event["event"] == "on_chain_end" and event["name"] == "step"]

    # 1. 每次执行具有不同的 run_id
    start_run_ids = [event["run_id"] for event in starts]
    assert len(starts) == 2
    assert len(set(start_run_ids)) == 2

    # 2./3. 同一次执行的开始和结束具有相同 run_id，可关联完整生命周期
    end_run_ids = sorted(event["run_id"] for event in ends)
    assert end_run_ids == sorted(start_run_ids)

    print("\n===== C: step 节点多次执行的 run_id =====")
    for summary in summarize(starts + ends):
        print(json.dumps(summary, ensure_ascii=False, default=str))


async def test_d_event_filtering_statistics(ticket_agent_context):
    """测试 D：事件过滤与统计。

    只把 name 属于业务节点集合且为 on_chain_start/on_chain_end 的事件
    记录为业务 Step；模型内部 Runnable 事件不得误认为 Graph Step。
    """
    fake_model = FakeChatModel(responses=[AIMessage(content="您好，我可以帮您查询售后工单。")])
    graph = build_ticket_agent_graph(fake_model)

    events = [
        event
        async for event in graph.astream_events(
            create_initial_state("你好"),
            version="v2",
            context=ticket_agent_context,
            config={"recursion_limit": 20},
        )
    ]

    # 根事件：Graph 自身的 on_chain_start（LangGraph 编译图的根 Runnable）。
    root_events = [
        event
        for event in events
        if event.get("event") in ("on_chain_start", "on_chain_end")
        and event.get("metadata", {}).get("langgraph_node") is None
    ]

    # 业务节点事件：name ∈ 业务节点集合 的 on_chain_start/on_chain_end
    business_events = [
        event
        for event in events
        if event.get("event") in ("on_chain_start", "on_chain_end")
        and event.get("name") in BUSINESS_NODE_NAMES
    ]

    # 模型内部 Runnable 事件：其余 on_chain_*/on_chat_model_* 事件
    internal_events = [
        event
        for event in events
        if event.get("event") in ("on_chain_start", "on_chain_end", "on_chat_model_start", "on_chat_model_end")
        and event.get("name") not in BUSINESS_NODE_NAMES
    ]

    per_node = {
        node: len([event for event in business_events if event["name"] == node])
        for node in sorted(BUSINESS_NODE_NAMES)
    }

    print("\n===== D: 统计 =====")
    print(json.dumps({
        "total_events": len(events),
        "root_chain_events": len(root_events),
        "root_names": sorted({event["name"] for event in root_events}),
        "business_step_events": len(business_events),
        "per_node_counts": per_node,
        "internal_runnable_events": len(internal_events),
        "internal_names": sorted({event["name"] for event in internal_events}),
    }, ensure_ascii=False, default=str))
    print_events("D: 业务节点事件", business_events)

    # 统计断言：正常路径 agent 与 complete 各一对，tools/error 不出现
    assert per_node == {"agent": 2, "complete": 2, "error": 0, "tools": 0}
    # 模型内部 Runnable 事件必须存在（Prompt / FakeChatModel RunnableLambda），
    # 且它们的 name 不能出现在业务节点集合中。
    assert len(internal_events) > 0
    assert BUSINESS_NODE_NAMES.isdisjoint({event["name"] for event in internal_events})
    # 业务 Step 事件的识别不依赖 metadata.langgraph_node 之外的条件：
    # 这些事件 metadata.langgraph_node 与 name 一致，均为真实业务节点。
    for event in business_events:
        assert event["metadata"]["langgraph_node"] == event["name"]

async def test_e_root_graph_final_output_matches_ainvoke(ticket_agent_context):
    """测试 E：astream_events 的根 Graph 输出与 ainvoke() 等价。

    两个独立 Graph 实例 + 独立 FakeChatModel + 等价初始 State。
    """
    initial_state = create_initial_state("你好")
    config = {"recursion_limit": 20}
    reply = "您好，我可以帮您查询售后工单。"

    # 第一个 Graph：ainvoke()
    graph_a = build_ticket_agent_graph(
        FakeChatModel(responses=[AIMessage(content=reply)])
    )
    result = await graph_a.ainvoke(initial_state, context=ticket_agent_context, config=config)

    # 第二个 Graph：astream_events(version="v2")
    graph_b = build_ticket_agent_graph(
        FakeChatModel(responses=[AIMessage(content=reply)])
    )
    events = [
        event
        async for event in graph_b.astream_events(
            initial_state,
            version="v2",
            context=ticket_agent_context,
            config=config,
        )
    ]

    # 根 Graph 事件：name="LangGraph" 且 metadata 无 langgraph_node（节点事件均有该键）
    root_ends = [
        event
        for event in events
        if event.get("event") == "on_chain_end"
        and event.get("name") == "LangGraph"
        and event.get("metadata", {}).get("langgraph_node") is None
    ]

    # 8. 根 Graph 最终输出只出现一次
    assert len(root_ends) == 1
    root_output = root_ends[0]["data"]["output"]

    def messages_signature(messages):
        """Message 对象签名：类型 + 内容，避免依赖不可靠的整体字符串化。"""
        return [
            (
                type(message).__name__,
                message.content
                if isinstance(message.content, str)
                else json.dumps(message.content, ensure_ascii=False, default=str),
            )
            for message in messages
        ]

    # 6. 根输出与 ainvoke() 等价
    assert root_output["task_status"] == result["task_status"] == "completed"
    for key in ("intent", "ticket_id", "error"):
        assert root_output[key] == result[key]
    assert messages_signature(root_output["messages"]) == messages_signature(result["messages"])
    assert len(root_output["messages"]) == len(result["messages"]) == 2

    # 7. 根输出包含完整业务 State 字段（而非某个节点的局部输出）
    assert set(root_output.keys()) == set(TicketAgentState.__annotations__.keys())
    assert set(root_output.keys()) == set(result.keys())

    # 真实样例
    print_events("E: 根 Graph on_chain_end", root_ends)
    print("\n===== E: 根输出 keys =====")
    print(json.dumps(sorted(root_output.keys()), ensure_ascii=False))
    print(json.dumps({
        "task_status": root_output["task_status"],
        "messages": messages_signature(root_output["messages"]),
    }, ensure_ascii=False, default=str))


async def test_f_real_node_exception_event():
    """测试 F：节点真正向外抛出异常时的事件行为。

    与测试 B（agent 内部捕获异常，表现为 on_chain_end）不同：这里节点异常
    会终止事件流。

    实测结论（langgraph 1.2.24 / langchain-core 1.8.5，见本文件提交时的
    运行输出）：astream_events(version="v2") 在节点抛异常时 **不会发出
    on_chain_error 事件**——事件流只包含根与节点的 on_chain_start，
    随后异常直接从 astream_events 迭代中抛出。
    因此本测试按实际行为断言，并保留已收到的事件样例，不做猜测。
    """
    class _BoomState(TypedDict):
        value: int

    def boom_node(state: _BoomState):
        raise RuntimeError("节点内部真实异常")

    builder = StateGraph(_BoomState)
    builder.add_node("boom", boom_node)
    builder.add_edge(START, "boom")
    builder.add_edge("boom", END)
    graph = builder.compile()

    events = []
    stream_error: Exception | None = None
    try:
        async for event in graph.astream_events({"value": 1}, version="v2"):
            events.append(event)
    except Exception as exc:  # 事件流迭代会抛出节点异常，这里保留已收到的事件
        stream_error = exc

    boom_starts = [
        event
        for event in events
        if event.get("event") == "on_chain_start" and event.get("name") == "boom"
    ]

    # 4. 节点的 on_chain_start 被捕获，且携带 run_id
    assert len(boom_starts) == 1
    boom_run_id = boom_starts[0]["run_id"]
    assert boom_run_id

    # 5./6. 实测：该版本不发出 on_chain_error（全流中不存在任何 on_chain_error 事件），
    # 异常信息只能从 astream_events 迭代抛出的异常中取得。
    assert [e for e in events if e.get("event") == "on_chain_error"] == []
    assert stream_error is not None
    assert isinstance(stream_error, RuntimeError)
    assert "节点内部真实异常" in str(stream_error)
    # boom 节点没有 on_chain_end（异常终止）
    assert [e for e in events if e.get("event") == "on_chain_end" and e.get("name") == "boom"] == []

    print_events("F: boom 节点事件（异常终止，无 on_chain_error）", events)
    print("\n===== F: 流迭代异常 =====")
    print(repr(stream_error))
