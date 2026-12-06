"""人工审批 API。

路由级要求 agent:approve 权限；服务层再按 tenant_id 做资源级隔离，
审批人只能看到并处理自己租户内的审批单。
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.dependencies.auth import CurrentUser
from app.api.dependencies.permission import require_permission
from app.api.deps import DBSession
from app.models.approval import ApprovalStatus
from app.schemas.approvals import ApprovalRejectRequest, ApprovalResponse
from app.services import approval_service

approval_router = APIRouter(
    prefix="/agent/approvals",
    tags=["Agent Approvals"],
    dependencies=[Depends(require_permission(approval_service.APPROVAL_PERMISSION))],
)


def _http_error(exc: Exception) -> HTTPException:
    """把服务层异常映射为稳定的 HTTP 语义。"""

    if isinstance(exc, approval_service.ApprovalNotFound):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, approval_service.ApprovalForbidden):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@approval_router.get("", response_model=list[ApprovalResponse])
async def list_approvals(
    db: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    status_filter: Annotated[
        ApprovalStatus | None, Query(alias="status")
    ] = None,
    run_id: Annotated[UUID | None, Query()] = None,
):
    """分页查询当前租户的审批单，按创建时间倒序返回。"""

    return await approval_service.list_approvals(
        db,
        current_user.tenant_id,
        page=page,
        page_size=page_size,
        status=status_filter,
        run_id=run_id,
    )


@approval_router.get("/{approval_id}", response_model=ApprovalResponse)
async def get_approval(
    approval_id: UUID, db: DBSession, current_user: CurrentUser
):
    """查询当前租户内的单条审批。"""

    try:
        return await approval_service.get_approval(
            db, current_user.tenant_id, approval_id
        )
    except approval_service.ApprovalNotFound as exc:
        raise _http_error(exc) from exc


@approval_router.post("/{approval_id}/approve", response_model=ApprovalResponse)
async def approve(
    approval_id: UUID, db: DBSession, current_user: CurrentUser
):
    """批准审批单：同一事务内更新审批、创建恢复任务并写事件。"""

    try:
        return await approval_service.approve(
            db,
            tenant_id=current_user.tenant_id,
            approver_id=current_user.id,
            approval_id=approval_id,
        )
    except (
        approval_service.ApprovalNotFound,
        approval_service.ApprovalForbidden,
        approval_service.ApprovalConflict,
    ) as exc:
        raise _http_error(exc) from exc


@approval_router.post("/{approval_id}/reject", response_model=ApprovalResponse)
async def reject(
    approval_id: UUID,
    db: DBSession,
    current_user: CurrentUser,
    data: ApprovalRejectRequest | None = None,
):
    """拒绝审批单，并创建恢复任务让 Graph 走拒绝分支。"""

    try:
        return await approval_service.reject(
            db,
            tenant_id=current_user.tenant_id,
            approver_id=current_user.id,
            approval_id=approval_id,
            reason=data.reason if data is not None else None,
        )
    except (
        approval_service.ApprovalNotFound,
        approval_service.ApprovalForbidden,
        approval_service.ApprovalConflict,
    ) as exc:
        raise _http_error(exc) from exc


@approval_router.post("/{approval_id}/cancel", response_model=ApprovalResponse)
async def cancel(
    approval_id: UUID, db: DBSession, current_user: CurrentUser
):
    """撤销待审批的审批单，并同步取消等待中的 Run。"""

    try:
        return await approval_service.cancel(
            db,
            tenant_id=current_user.tenant_id,
            actor_id=current_user.id,
            approval_id=approval_id,
        )
    except (
        approval_service.ApprovalNotFound,
        approval_service.ApprovalForbidden,
        approval_service.ApprovalConflict,
    ) as exc:
        raise _http_error(exc) from exc
