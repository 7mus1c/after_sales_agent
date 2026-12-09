"""审计查询 API。

只提供只读接口：没有任何修改或删除审计记录的入口。
路由级要求 audit:read 权限；租户范围一律取自已认证用户，不接受客户端传参。
"""

from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.dependencies.auth import CurrentUser
from app.api.dependencies.permission import require_permission
from app.api.deps import DBSession
from app.models.audit_log import AuditResult
from app.schemas.audit import AuditLogPage, AuditLogResponse
from app.services import audit_service

router = APIRouter(
    prefix="/audit-logs",
    tags=["Audit Logs"],
    dependencies=[Depends(require_permission(audit_service.READ_PERMISSION))],
)


def _as_utc(value: datetime | None) -> datetime | None:
    """客户端可能传不带时区的时间，统一按 UTC 解释，避免比较歧义。"""

    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@router.get("", response_model=AuditLogPage)
async def list_audit_logs(
    db: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    action: Annotated[str | None, Query(max_length=100)] = None,
    actor_id: Annotated[UUID | None, Query()] = None,
    resource_type: Annotated[str | None, Query(max_length=50)] = None,
    resource_id: Annotated[UUID | None, Query()] = None,
    run_id: Annotated[UUID | None, Query()] = None,
    result: Annotated[AuditResult | None, Query()] = None,
    start_time: Annotated[datetime | None, Query()] = None,
    end_time: Annotated[datetime | None, Query()] = None,
):
    """按当前租户分页查询审计，支持操作类型、操作者、对象、Run 与时间过滤。"""

    try:
        items, total = await audit_service.list_audit_logs(
            db,
            tenant_id=current_user.tenant_id,
            page=page,
            page_size=page_size,
            action=action,
            actor_id=actor_id,
            resource_type=resource_type,
            resource_id=resource_id,
            run_id=run_id,
            result=result.value if result is not None else None,
            start_time=_as_utc(start_time),
            end_time=_as_utc(end_time),
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)
        ) from error

    return AuditLogPage(
        items=[AuditLogResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{audit_id}", response_model=AuditLogResponse)
async def get_audit_log(
    audit_id: UUID, db: DBSession, current_user: CurrentUser
):
    """查询当前租户内的一条审计记录；跨租户一律按不存在处理。"""

    audit = await audit_service.get_audit_log(
        db, tenant_id=current_user.tenant_id, audit_id=audit_id
    )
    if audit is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="审计记录不存在"
        )
    return AuditLogResponse.model_validate(audit)
