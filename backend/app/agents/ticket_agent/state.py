from typing import Annotated, Literal

from langchain_core.messages import AnyMessage
from langgraph.graph import add_messages
from typing_extensions import NotRequired, TypedDict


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

    # 8.18 复杂投诉研判：结构化报告（JSON 可序列化，不含运行时对象）。
    # 只有确定性路由判定为复杂投诉时才存在；普通请求保持缺省。
    complaint_triage: NotRequired[dict | None]

    # 研判状态：routed_to_triage / single_agent / skipped_* / succeeded 等。
    complaint_triage_status: NotRequired[str | None]
