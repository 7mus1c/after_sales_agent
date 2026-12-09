from langchain_core.prompts import (
    ChatPromptTemplate,
    MessagesPlaceholder,
)
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.nodes.agent_node import create_agent_node
from app.agents.ticket_agent.nodes.complete_node import complete_node
from app.agents.ticket_agent.nodes.error_node import error_node
from app.agents.ticket_agent.prompts import SYSTEM_PROMPT
from app.agents.ticket_agent.state import TicketAgentState
from app.agents.ticket_agent.tools import ALL_TOOLS
from app.agents.ticket_agent.tool_call_binding import bind_tool_call_id


def route_after_agent(state: TicketAgentState):
    """判断 Agent Node 执行后的下一步。"""

    # 优先处理执行失败。
    if state.get("task_status") == "failed":
        return "error"

    # 其他情况继续使用 LangGraph 的工具调用判断。
    return tools_condition(state)


def build_ticket_agent_graph(model, checkpointer=None):
    """构建售后工单 Agent 执行图。

    checkpointer 由调用方注入：生产环境的 API 与 Worker 共用 PostgreSQL
    Checkpointer，普通单测可以不传，保持无状态执行。
    """

    # LangChain：绑定工具
    model_with_tools = model.bind_tools(ALL_TOOLS)

    # LangChain：构建 Prompt 定义聊天模型的消息模板
    # complaint_triage_section 只在复杂投诉研判后被填入结构化摘要；
    # 普通请求为空字符串，保持原有 Prompt 与执行路径不变。
    prompt = ChatPromptTemplate.from_messages(
        [
            ("system", SYSTEM_PROMPT + "\n{complaint_triage_section}"),
            # 包含用户请求和历史消息 需要将动态消息历史记录加入 Prompt。
            MessagesPlaceholder(variable_name="messages"),
        ]
    )

    # LangChain：组合 Prompt 和 Model
    agent_runnable = prompt | model_with_tools

    # 创建 Agent Node
    agent_node = create_agent_node(agent_runnable)

    # 创建 StateGraph
    graph = StateGraph(TicketAgentState, context_schema=TicketAgentContext)

    # 注册节点
    graph.add_node("agent", agent_node)
    graph.add_node(
        "tools", ToolNode(ALL_TOOLS, awrap_tool_call=bind_tool_call_id)
    )
    graph.add_node("complete", complete_node)
    graph.add_node("error", error_node)

    # 定义入口
    graph.add_edge(START, "agent")

    # 条件路由
    graph.add_conditional_edges(
        "agent",
        route_after_agent,
        {
            "tools": "tools",
            END: "complete",
            "error": "error",
        },
    )

    # 错误处理
    graph.add_edge("error", END)

    # 工具执行后返回 Agent
    graph.add_edge("tools", "agent")

    # 正常完成后结束
    graph.add_edge("complete", END)

    return graph.compile(checkpointer=checkpointer)
