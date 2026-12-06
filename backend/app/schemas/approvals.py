from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.approval import ApprovalStatus


class ApprovalResponse(BaseModel):
    """审批单详情，历史查询和审批操作共用。"""

    model_config = ConfigDict(from_attributes=True)

    # ORM 主键叫 id，对外统一返回 approval_id。
    approval_id: UUID = Field(validation_alias="id")
    # 业务审批不依赖 Agent Run：这些字段可以为空。
    run_id: UUID | None = None
    attempt: int | None = None
    tool_call_id: str | None = None
    tool_name: str
    business_type: str | None = None
    business_id: UUID | None = None
    status: ApprovalStatus
    approval_type: str
    title: str
    description: str | None
    payload_snapshot: dict
    requested_by: UUID
    decided_by: UUID | None
    decision: str | None
    rejection_reason: str | None
    expires_at: datetime
    decided_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ApprovalRejectRequest(BaseModel):
    """拒绝审批时可选填写原因，便于申请人和审计追踪。"""

    reason: str | None = Field(default=None, max_length=1000)
