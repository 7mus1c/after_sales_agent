from langchain_core.messages import AIMessage

from app.agents.ticket_agent.state import TicketAgentState


def error_node(state: TicketAgentState):
    """统一处理 Agent 执行失败后的结束流程。"""

    error_message = state.get("error") or "Agent 执行失败。"

    return {
        "messages": [AIMessage(content=f"抱歉，当前无法完成这次请求。{error_message}")],
        "task_status": "failed",
        "error": error_message,
        "complaint_triage": state.get("complaint_triage"),
        "complaint_triage_status": state.get("complaint_triage_status"),
    }
