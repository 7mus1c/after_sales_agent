from uuid import UUID

from langchain_core.messages import AnyMessage, HumanMessage
from langchain_core.runnables import RunnableConfig

from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.state import TicketAgentState


def extract_agent_response(messages: list[AnyMessage]) -> str:
    """将最后一条 Agent 消息转换为 API 和 Worker 共用的纯文本结果。"""

    if not messages:
        return "Agent 未返回消息。"

    content = messages[-1].content

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        # 有的模型用内容块返回回复，这里只拼接文本块。
        text_parts = [
            item["text"]
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ]

        if text_parts:
            return "\n".join(text_parts)

    return str(content)


async def run_ticket_agent(
    graph,
    message: str,
    context: TicketAgentContext,
    *,
    run_id: UUID | None = None,
) -> TicketAgentState:
    """用调用方提供的数据库会话和用户身份执行一次工单 Agent 图。

    API 和 Worker 共用这个入口。后台调用传入业务 Run ID 后，日志和追踪
    可以用同一编号关联这次执行。
    """

    initial_state: TicketAgentState = {
        "messages": [
            HumanMessage(content=message),
        ],
        "intent": None,
        "ticket_id": None,
        "task_status": "pending",
        "error": None,
    }

    config: RunnableConfig = {"recursion_limit": 20}
    if run_id is not None:
        # 给 LangSmith Trace 附上业务 Run ID，方便从任务记录找到模型和工具调用。
        config["metadata"] = {"agent_run_id": str(run_id)}

    result = await graph.ainvoke(
        initial_state,
        context=context,
        config=config,
    )

    return result
