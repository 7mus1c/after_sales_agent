from pydantic import BaseModel, Field


class AgentChatRequest(BaseModel):
    message: str = Field(
        min_length=1,
        max_length=5000,
        description="用户发送给 Agent 的消息",
    )


class AgentChatResponse(BaseModel):
    response: str = Field(description="Agent 回复用户的消息")
    task_status: str = Field(description="当前任务状态")
