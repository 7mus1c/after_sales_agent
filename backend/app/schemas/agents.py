from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.agent_run import AgentRunStatus
from app.models.run_event import RunEventType
from app.schemas.knowledge import Citation
from app.services.trace_sanitizer import sanitize_text


class AgentChatRequest(BaseModel):
    message: str = Field(
        min_length=1,
        max_length=5000,
        description="用户发送给 Agent 的消息",
    )


class AgentChatResponse(BaseModel):
    response: str = Field(description="Agent 回复用户的消息")
    task_status: str = Field(description="当前任务状态")
    citations: list[Citation] = Field(
        default_factory=list,
        description="本次回答引用的知识片段；没有检索证据时为空",
    )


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
    citations: list[Citation] = Field(
        default_factory=list,
        description="后端根据真实检索结果写入的引用；历史 Run 为空数组",
    )

    @field_validator("citations", mode="before")
    @classmethod
    def _empty_citations(cls, value):
        # 历史 Run 的 citations 列是 NULL；对外统一归一化为空数组。
        return value or []


class AgentRunRetryRequest(BaseModel):
    """指定要重试的失败尝试，避免旧请求误触发新一轮重试。"""

    attempt: int = Field(ge=1, description="要重试的失败尝试编号")


class RunEventResponse(BaseModel):
    """一条状态变更事件。历史查询和之后的 SSE 推送共用这个结构。"""

    model_config = ConfigDict(from_attributes=True)

    seq: int = Field(description="Run 内的序号，从 1 开始递增")
    event_type: RunEventType
    status: AgentRunStatus | None = Field(
        description="变更后的 Run 状态；仅 status_changed 事件有值，Step/Tool 事件为 null"
    )
    attempt: int = Field(description="事件所属的执行尝试编号")
    error: str | None = Field(description="失败原因，只有失败类事件有值")
    step_id: UUID | None = Field(
        description="LangGraph 节点执行事件 run_id；仅 Step 事件有值"
    )
    step_name: str | None = Field(description="节点名称；仅 Step 事件有值")
    tool_id: UUID | None = Field(
        description="LangChain Tool Runnable 的 run_id；仅 Tool 事件有值"
    )
    tool_name: str | None = Field(description="工具名称；仅 Tool 事件有值")
    success: bool | None = Field(
        description="工具的业务执行结果；仅 tool_completed 事件可能为 true/false"
    )
    error_type: str | None = Field(description="工具异常类型；仅 tool_failed 事件有值")
    approval_id: UUID | None = Field(
        description="关联的审批单 ID；仅 approval_* 事件有值"
    )
    knowledge_search_id: UUID | None = Field(
        default=None,
        description="一次知识库检索的稳定 ID；仅 knowledge_search_* 事件有值",
    )
    hit_count: int | None = Field(
        default=None,
        description="命中切片数；仅 knowledge_search_completed 事件有值",
    )
    created_at: datetime

    @field_validator("error", mode="before")
    @classmethod
    def _sanitize_error(cls, value: str | None) -> str | None:
        """错误文本可能夹带用户输入，统一在响应构造边界脱敏并限制长度。

        历史事件查询和 SSE 推送都经过本模型，因此两边的展示结果必然一致；
        只影响响应对象，数据库中的 RunEvent.error 原值保持不变。
        """

        return sanitize_text(value).preview
