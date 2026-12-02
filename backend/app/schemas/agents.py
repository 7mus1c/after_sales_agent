from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.agent_run import AgentRunStatus


class AgentChatRequest(BaseModel):
    message: str = Field(
        min_length=1,
        max_length=5000,
        description="用户发送给 Agent 的消息",
    )


class AgentChatResponse(BaseModel):
    response: str = Field(description="Agent 回复用户的消息")
    task_status: str = Field(description="当前任务状态")


class AgentRunAccepted(BaseModel):
    """提交或重新入队后立即返回的任务编号和状态。"""

    run_id: UUID
    status: AgentRunStatus


class AgentRunSummary(AgentRunAccepted):
    """列表每一项的请求、状态和时间信息。"""

    model_config = ConfigDict(from_attributes=True)

    # ORM 主键叫 id，对外统一返回 run_id。
    run_id: UUID = Field(validation_alias="id")
    message: str
    attempt: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class AgentRunResponse(AgentRunSummary):
    """详情在列表摘要的基础上返回结果、错误和关联工单。"""

    ticket_id: UUID | None
    result: str | None
    error: str | None


class AgentRunRetryRequest(BaseModel):
    """指定要重试的失败尝试，避免旧请求误触发新一轮重试。"""

    attempt: int = Field(ge=1, description="要重试的失败尝试编号")
