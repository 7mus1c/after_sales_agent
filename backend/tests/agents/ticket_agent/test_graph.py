from app.agents.ticket_agent.graph import (
    build_ticket_agent_graph,
    route_after_agent,
)
from app.agents.ticket_agent.state import TicketAgentState
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.graph import END

from tests.agents.ticket_agent.conftest import FakeChatModel


def create_initial_state(message: str) -> TicketAgentState:
    """
    创建 Agent 初始 State。

    这里与 application.py 中的初始 State 保持一致，
    避免测试使用与生产代码不同的数据结构。
    """
    return {
        "messages": [HumanMessage(content=message)],
        "intent": None,
        "ticket_id": None,
        "task_status": "pending",
        "error": None,
    }


def test_route_after_agent_routes_to_tools():
    """
    模型返回工具调用时，Graph 应进入 tools 节点。
    """
    state = create_initial_state("查询我的工单")

    state["messages"].append(
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "list_tickets_tool",
                    "args": {
                        "page": 1,
                        "page_size": 10,
                    },
                    "id": "call_list_001",
                    "type": "tool_call",
                }
            ],
        )
    )

    assert route_after_agent(state) == "tools"


def test_route_after_agent_routes_to_end_when_no_tool_call():
    """
    模型没有请求工具时，tools_condition 应返回 END。
    """
    state = create_initial_state("你好")

    state["messages"].append(AIMessage(content="您好，我可以帮您处理售后工单。"))

    assert route_after_agent(state) == END


def test_route_after_agent_routes_to_error_when_failed():
    """
    Agent 状态为 failed 时，应优先进入 error 节点。
    """
    state = create_initial_state("查询工单")

    state["task_status"] = "failed"
    state["error"] = "模型服务异常"

    assert route_after_agent(state) == "error"


async def test_graph_completes_normal_conversation(
    ticket_agent_context,
):
    """
    验证 Graph 的基础执行链路：

    START
      ↓
    agent
      ↓
    complete
      ↓
    END

    使用 FakeChatModel，不调用真实模型。
    """
    fake_model = FakeChatModel(
        responses=[AIMessage(content="您好，我可以帮您查询售后工单。")]
    )

    graph = build_ticket_agent_graph(fake_model)

    result = await graph.ainvoke(
        create_initial_state("你好"),
        context=ticket_agent_context,
        config={"recursion_limit": 20},
    )

    # Graph 正常结束
    assert result["task_status"] == "completed"

    # 最终消息来自模型
    assert result["messages"][-1].content == ("您好，我可以帮您查询售后工单。")

    # 模型只调用一次
    assert fake_model.invocation_count == 1

    # Graph 构建时绑定了全部业务工具（工单 + 订单 + 售后）
    from app.agents.ticket_agent.tools import ALL_TOOLS

    assert len(fake_model.bound_tools) == len(ALL_TOOLS)
