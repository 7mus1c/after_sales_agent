"""审计查询 API 的响应模型。"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.audit_log import AuditResult


class AuditLogResponse(BaseModel):
    """一条审计记录。快照本身已经是安全摘要，不含原始敏感数据。"""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    tenant_id: UUID
    actor_id: UUID | None
    action: str
    resource_type: str
    resource_id: UUID | None
    run_id: UUID | None
    result: AuditResult
    before_snapshot: dict | None
    after_snapshot: dict | None
    # ORM 属性叫 audit_metadata（metadata 是 SQLAlchemy 保留属性），
    # 对外仍然按需求返回 metadata 字段名。
    metadata: dict | None = Field(default=None, validation_alias="audit_metadata")
    created_at: datetime


class AuditLogPage(BaseModel):
    """分页结果；total 用于前端判断是否还有下一页。"""

    items: list[AuditLogResponse]
    total: int
    page: int
    page_size: int
