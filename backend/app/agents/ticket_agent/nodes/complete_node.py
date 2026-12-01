from app.agents.ticket_agent.state import TicketAgentState


def complete_node(state: TicketAgentState):
    """标记 Agent 任务正常完成。"""

    return {
        "task_status": "completed",
        "error": None,
    }
