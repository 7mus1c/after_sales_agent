from app.agents.ticket_agent.state import TicketAgentState


def complete_node(state: TicketAgentState):
    """标记 Agent 任务正常完成。"""

    return {
        "task_status": "completed",
        "error": None,
        # 显式回填研判字段：即使本次没有触发研判，最终 State 也包含完整键，
        # 便于 Checkpoint 恢复和调用方读取。
        "complaint_triage": state.get("complaint_triage"),
        "complaint_triage_status": state.get("complaint_triage_status"),
    }
