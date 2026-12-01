from langchain_core.messages import HumanMessage

from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.state import TicketAgentState


async def run_ticket_agent(
    graph,
    message: str,
    context: TicketAgentContext,
) -> TicketAgentState:
    """执行一次售后工单 Agent 请求。"""

    initial_state: TicketAgentState = {
        "messages": [
            HumanMessage(content=message),
        ],
        "intent": None,
        "ticket_id": None,
        "task_status": "pending",
        "error": None,
    }

    result = await graph.ainvoke(
        initial_state,
        context=context,
        config={
            "recursion_limit": 20,
        },
    )

    return result
