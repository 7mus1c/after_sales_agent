from typing import Annotated, Literal

from langchain_core.messages import AnyMessage
from langgraph.graph import add_messages
from typing_extensions import TypedDict


class TicketAgentState(TypedDict):
    """售后工单 Agent 的执行状态。"""

    # 对话历史：使用 add_messages 合并消息
    messages: Annotated[list[AnyMessage], add_messages]

    # 当前识别出的业务意图
    intent: str | None

    # 当前任务关联的工单 ID
    ticket_id: str | None

    # 当前 Agent 任务的执行状态
    task_status: Literal[
        "pending",
        "running",
        "completed",
        "failed",
    ]

    # 当前执行错误
    error: str | None
