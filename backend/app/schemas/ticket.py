import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class TicketCreate(BaseModel):
    """创建工单请求。"""

    title: str = Field(
        min_length=1,
        max_length=200,
        description="工单标题",
    )

    description: str = Field(
        min_length=1,
        max_length=5000,
        description="工单详细描述",
    )

    priority: Literal["low", "medium", "high", "urgent"] = Field(
        default="medium",
        description="工单优先级",
    )


class TicketUpdate(BaseModel):
    """更新工单请求，支持局部更新。"""

    title: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="工单标题",
    )

    description: str | None = Field(
        default=None,
        min_length=1,
        max_length=5000,
        description="工单详细描述",
    )

    priority: Literal["low", "medium", "high", "urgent"] | None = Field(
        default=None,
        description="工单优先级",
    )


class TicketResponse(BaseModel):
    """工单详情响应。"""

    id: uuid.UUID
    customer_id: uuid.UUID
    assignee_id: uuid.UUID | None

    title: str
    description: str
    status: str
    priority: str

    created_at: datetime
    updated_at: datetime
    # 负责将 ORM 对象转换成响应 Schema 实例。
    model_config = ConfigDict(from_attributes=True)


class TicketListResponse(BaseModel):
    """工单分页列表响应。"""

    items: list[TicketResponse]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)


class TicketAssignRequest(BaseModel):
    """分配工单处理人请求。"""

    assignee_id: uuid.UUID


class TicketStatusUpdate(BaseModel):
    """工单状态变更请求。"""

    status: Literal[
        "open",
        "in_progress",
        "resolved",
        "closed",
    ] = Field(
        description="目标工单状态",
    )
