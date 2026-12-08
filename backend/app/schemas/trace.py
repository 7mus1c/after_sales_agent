"""执行轨迹控制台的响应模型。

所有字段都来自后端持久化事实：
- Run / 事件 / ToolExecution / Approval / Citation / ModelCall / Checkpoint；
- 快照类字段一律是脱敏后的摘要，绝不返回原始 JSONB；
- 缺失数据用 available=False / complete=False 表达，不用 0 代替。
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from app.models.agent_run import AgentRunStatus
from app.schemas.agents import RunEventResponse


class TokenUsage(BaseModel):
    """Token 统计。available=False 表示 Provider 没有返回真实用量。"""

    available: bool = Field(description="是否所有计入的调用都返回了真实 Token")
    input_tokens: int | None = Field(description="输入 Token；不可用时为 null")
    output_tokens: int | None = Field(description="输出 Token；不可用时为 null")
    total_tokens: int | None = Field(description="总 Token；不可用时为 null")
    calls: int = Field(default=0, description="计入统计的模型调用数")
    calls_without_usage: int = Field(
        default=0, description="没有返回 Token 用量的模型调用数"
    )


class DurationWindow(BaseModel):
    """一段时间窗口；complete=False 表示缺少结束事件。"""

    started_at: datetime | None
    finished_at: datetime | None
    duration_ms: int | None
    complete: bool


class AggregateDuration(BaseModel):
    """多条记录耗时之和；incomplete_count>0 表示包含未完成的记录。"""

    total_ms: int | None
    item_count: int
    incomplete_count: int
    complete: bool


class TraceRunInfo(BaseModel):
    run_id: UUID
    status: AgentRunStatus
    message: str
    attempt: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    ticket_id: UUID | None
    error: str | None
    result_available: bool
    citations_count: int
    thread_id: str = Field(description="本次 Attempt 的服务端 Checkpoint 线程 ID")


class AttemptSummary(BaseModel):
    attempt: int
    status: AgentRunStatus | None = Field(
        description="该 Attempt 最后一个状态事件；没有状态事件时为 null"
    )
    started_at: datetime | None
    finished_at: datetime | None
    error: str | None
    event_count: int
    has_approval_wait: bool = Field(description="该 Attempt 是否经过审批等待")
    recovered: bool = Field(description="该 Attempt 是否发生过崩溃恢复接管")
    retried: bool = Field(description="该 Attempt 是否已被后续 Attempt 重试")
    superseded_by: int | None = Field(description="重试后的新 Attempt 编号")
    duration: DurationWindow
    tokens: TokenUsage
    step_count: int
    step_duration: AggregateDuration
    model_call_count: int
    model_duration: AggregateDuration
    tool_call_count: int
    tool_duration: AggregateDuration
    knowledge_search_count: int
    knowledge_duration: AggregateDuration
    approval_count: int


class TraceTotals(BaseModel):
    run_duration: DurationWindow
    tokens: TokenUsage
    steps: int
    step_duration: AggregateDuration
    model_calls: int
    model_duration: AggregateDuration
    tool_calls: int
    tool_duration: AggregateDuration
    knowledge_searches: int
    knowledge_duration: AggregateDuration
    approvals: int
    citations: int


class TraceOverview(BaseModel):
    run: TraceRunInfo
    attempts: list[AttemptSummary]
    totals: TraceTotals


class RunEventPage(BaseModel):
    items: list[RunEventResponse]
    total: int
    page: int
    page_size: int


class ToolCallDetail(BaseModel):
    tool_id: UUID | None = Field(description="时间线 Tool 事件的 Runnable ID")
    tool_call_id: str | None = Field(description="模型 Tool Call ID；无执行记录时为空")
    tool_name: str
    status: str = Field(
        description=(
            "running、succeeded、business_failed、unknown_result、failed；"
            "succeeded/failed 表示工具执行结果，business_failed/unknown_result "
            "表示执行完成但业务结果失败或未知"
        )
    )
    business_success: bool | None = Field(
        description="工具输出中的业务 success；未知时为 null"
    )
    started_at: datetime | None
    finished_at: datetime | None
    duration: DurationWindow
    snapshot_available: bool = Field(
        description="是否存在持久化执行快照；只读工具通常没有"
    )
    input_summary: Any | None = Field(description="脱敏后的输入摘要")
    output_summary: Any | None = Field(description="脱敏后的输出摘要")
    redacted_fields: int = Field(description="被脱敏的字段/取值数量")
    hidden_fields: int = Field(
        default=0,
        description="因不在展示白名单而被隐藏的字段数量",
    )
    truncated: bool
    error_type: str | None
    error: str | None
    seq_started: int | None
    seq_finished: int | None


class ToolCallPage(BaseModel):
    items: list[ToolCallDetail]
    total: int
    page: int
    page_size: int


class KnowledgeSearchDetail(BaseModel):
    knowledge_search_id: UUID
    status: str = Field(description="running、completed、failed")
    started_at: datetime | None
    finished_at: datetime | None
    duration: DurationWindow
    hit_count: int | None
    error: str | None


class CitationTrace(BaseModel):
    """引用详情；accessible=False 表示当前已无权访问该文档/版本。"""

    citation_id: str
    accessible: bool
    attempt: int | None
    document_id: str | None
    document_version_id: str | None
    chunk_id: str | None
    document_title: str | None
    page_number: int | None
    section_title: str | None
    excerpt: str | None


class KnowledgeTrace(BaseModel):
    searches: list[KnowledgeSearchDetail]
    citations: list[CitationTrace]


class RunApprovalDetail(BaseModel):
    approval_id: UUID
    attempt: int | None
    tool_name: str
    tool_call_id: str | None
    approval_type: str
    title: str
    description: str | None
    status: str
    decision: str | None
    requested_by: UUID
    decided_by: UUID | None
    rejection_reason: str | None
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None
    payload_summary: Any | None = Field(description="脱敏后的参数快照摘要")
    redacted_fields: int
    hidden_fields: int = Field(
        default=0,
        description="因不在展示白名单而被隐藏的字段数量",
    )
    truncated: bool


class ModelCallDetail(BaseModel):
    call_id: str
    model_name: str | None
    node_name: str | None
    status: str = Field(description="running、succeeded、failed")
    started_at: datetime | None
    finished_at: datetime | None
    duration: DurationWindow
    tokens: TokenUsage
    error_type: str | None


class ModelCallList(BaseModel):
    items: list[ModelCallDetail]
    tokens: TokenUsage
    duration: AggregateDuration


class CheckpointSummary(BaseModel):
    checkpoint_id: str
    parent_checkpoint_id: str | None
    checkpoint_ns: str
    thread_id: str
    created_at: datetime | None
    step: int | None = Field(description="LangGraph checkpoint metadata 中的步数")
    source: str | None = Field(description="input、loop、update 等来源")


class CheckpointPage(BaseModel):
    items: list[CheckpointSummary]
    total: int
    page: int
    page_size: int


class CheckpointDetail(CheckpointSummary):
    """只读 Checkpoint 详情：仅白名单字段，不返回原始 messages 与 Prompt。"""

    updated_channels: list[str] = Field(description="本次 Checkpoint 更新的通道名")
    channel_names: list[str] = Field(description="状态中存在值的通道名")
    has_messages: bool = Field(description="状态中是否包含消息通道")
    message_count: int | None = Field(
        description="仅当消息以内联数组存储时可数；其余为 null"
    )
    state: dict[str, Any] = Field(
        description="白名单内的安全状态摘要（task_status/intent/ticket_id 等）"
    )
