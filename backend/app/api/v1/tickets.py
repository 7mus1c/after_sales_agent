from typing import Annotated, Literal
from uuid import UUID

from app.api.dependencies.auth import CurrentUser
from app.api.dependencies.permission import require_permission
from app.api.deps import DBSession
from app.schemas.ticket import (
    TicketAssignRequest,
    TicketCreate,
    TicketListResponse,
    TicketResponse,
    TicketStatusUpdate,
    TicketUpdate,
)
from app.services import ticket_service
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

router = APIRouter(
    prefix="/tickets",
    tags=["工单管理"],
)


def handle_service_error(error: ValueError) -> None:
    """将 Service 层的 ValueError 业务异常转换为对应的 HTTP 状态码。

    分层约定：Service 只抛 ValueError，不感知 HTTP；
    路由层负责把业务语义翻译成 HTTP 语义。
    """

    message = str(error)

    # 数据不存在 → 404
    if message == "工单不存在":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=message,
        )

    # 权限不足 → 403
    if message == "只有工单处理人员才能执行此操作":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=message,
        )

    # 其余业务校验失败（状态机不允许、处理人无效等）→ 400
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=message,
    )


@router.post(
    "",
    response_model=TicketResponse,
    status_code=status.HTTP_201_CREATED,
    summary="创建工单",
    # 路由级权限校验：需要 ticket:create 权限才能访问
    dependencies=[Depends(require_permission("ticket:create"))],
)
async def create_ticket(
    data: TicketCreate,
    db: DBSession,
    current_user: CurrentUser,
):
    """创建当前登录用户所属租户的工单。"""

    # 租户和创建者都取自当前登录用户（不信任客户端传入，防止跨租户写入）
    return await ticket_service.create_ticket(
        db=db,
        tenant_id=current_user.tenant_id,
        customer_id=current_user.id,
        data=data,
    )


@router.get(
    "",
    response_model=TicketListResponse,
    summary="查询工单列表",
    dependencies=[Depends(require_permission("ticket:read"))],
)
async def list_tickets(
    db: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    # status_filter: 查询参数名为 status，但与 http status 概念易混，函数参数改名为 status_filter
    # priority: 优先级过滤，均为可选参数（None 表示不过滤）
    status_filter: Literal["open", "in_progress", "resolved", "closed"] | None = Query(
        default=None, alias="status"
    ),
    priority: Literal["low", "medium", "high", "urgent"] | None = None,
):
    """分页查询当前租户的工单。"""

    # page/page_size 由 Query 校验范围（>=1，page_size<=100）
    tickets, total = await ticket_service.list_tickets(
        db=db,
        tenant_id=current_user.tenant_id,
        page=page,
        page_size=page_size,
        status=status_filter,
        priority=priority,
        requester_id=current_user.id,
    )

    # 返回分页信封结构：数据 + 总数 + 分页参数（供前端渲染分页器）
    return {
        "items": tickets,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get(
    "/{ticket_id}",
    response_model=TicketResponse,
    summary="查询工单详情",
    dependencies=[Depends(require_permission("ticket:read"))],
)
async def get_ticket(
    ticket_id: UUID,
    db: DBSession,
    current_user: CurrentUser,
):
    """查询当前租户的工单详情。"""

    # Service 层抛 ValueError 表示业务校验失败，统一转换为 HTTP 异常
    try:
        return await ticket_service.get_ticket(
            db=db,
            tenant_id=current_user.tenant_id,
            ticket_id=ticket_id,
            requester_id=current_user.id,
        )
    except ValueError as error:
        handle_service_error(error)


@router.patch(
    "/{ticket_id}",
    response_model=TicketResponse,
    summary="更新工单",
    # PATCH = 部分更新，只改请求中显式传入的字段
    dependencies=[Depends(require_permission("ticket:update"))],
)
async def update_ticket(
    ticket_id: UUID,
    data: TicketUpdate,
    db: DBSession,
    current_user: CurrentUser,
):
    """更新工单基本信息。"""

    try:
        return await ticket_service.update_ticket(
            db=db,
            tenant_id=current_user.tenant_id,
            ticket_id=ticket_id,
            requester_id=current_user.id,
            data=data,
        )
    except ValueError as error:
        handle_service_error(error)


@router.patch(
    "/{ticket_id}/assignee",
    response_model=TicketResponse,
    summary="分配工单处理人",
    # 分配处理人归入 ticket:update 权限（也可按需拆分为独立权限）
    dependencies=[Depends(require_permission("ticket:update"))],
)
async def assign_ticket(
    ticket_id: UUID,
    data: TicketAssignRequest,
    db: DBSession,
    current_user: CurrentUser,
):
    """为工单分配处理人。"""

    try:
        return await ticket_service.assign_ticket(
            db=db,
            tenant_id=current_user.tenant_id,
            ticket_id=ticket_id,
            requester_id=current_user.id,
            assignee_id=data.assignee_id,
        )
    except ValueError as error:
        handle_service_error(error)


@router.delete(
    "/{ticket_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除工单",
    dependencies=[Depends(require_permission("ticket:delete"))],
)
async def delete_ticket(
    ticket_id: UUID,
    db: DBSession,
    current_user: CurrentUser,
):
    """删除当前租户的工单。"""

    try:
        await ticket_service.delete_ticket(
            db=db,
            tenant_id=current_user.tenant_id,
            ticket_id=ticket_id,
            requester_id=current_user.id,
        )
    except ValueError as error:
        handle_service_error(error)

    # 204 响应无 body，必须显式返回空 Response
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch(
    "/{ticket_id}/status",
    response_model=TicketResponse,
    summary="变更工单状态",
    # 状态流转规则由 Service 层的 ALLOWED_STATUS_TRANSITIONS 状态机控制
    dependencies=[Depends(require_permission("ticket:update"))],
)
async def change_ticket_status(
    ticket_id: UUID,
    data: TicketStatusUpdate,
    db: DBSession,
    current_user: CurrentUser,
):
    """变更工单状态。"""

    # 状态机不允许的流转由 Service 抛 ValueError → 400
    try:
        return await ticket_service.change_ticket_status(
            db=db,
            tenant_id=current_user.tenant_id,
            ticket_id=ticket_id,
            new_status=data.status,
            requester_id=current_user.id,
        )
    except ValueError as error:
        handle_service_error(error)
