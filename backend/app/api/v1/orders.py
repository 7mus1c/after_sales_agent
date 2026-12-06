"""订单与物流查询 API。

租户来自当前登录用户，客户端不能指定；用户只能查询自己的订单。
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.adapters.logistics import LogisticsUnavailable
from app.api.dependencies.auth import CurrentUser
from app.api.dependencies.permission import require_permission
from app.api.deps import DBSession
from app.schemas.order import (
    LogisticsResponse,
    OrderItemResponse,
    OrderListResponse,
    OrderResponse,
)
from app.services import order_service

router = APIRouter(prefix="/orders", tags=["订单与物流"])


def _handle_error(error: Exception) -> None:
    if isinstance(error, PermissionError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(error)
        )
    if isinstance(error, LookupError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(error)
        )
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)
    )


def _order_payload(order, items) -> dict:
    return {
        "id": order.id,
        "order_no": order.order_no,
        "status": order.status,
        "currency": order.currency,
        "total_amount": order.total_amount,
        "refunded_amount": order.refunded_amount,
        "paid_at": order.paid_at,
        "created_at": order.created_at,
        "items": [OrderItemResponse.model_validate(item) for item in items],
    }


@router.get(
    "",
    response_model=OrderListResponse,
    summary="查询我的订单列表",
    dependencies=[Depends(require_permission("order:read"))],
)
async def list_orders(
    db: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
):
    orders, total = await order_service.list_orders(
        db,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        page=page,
        page_size=page_size,
    )
    items = []
    for order in orders:
        items.append(
            _order_payload(
                order, await order_service.list_order_items(db, order.id)
            )
        )
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get(
    "/{order_id}",
    response_model=OrderResponse,
    summary="查询订单详情",
    dependencies=[Depends(require_permission("order:read"))],
)
async def get_order(
    order_id: UUID, db: DBSession, current_user: CurrentUser
):
    try:
        order = await order_service.get_order(
            db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            order_id=order_id,
        )
    except Exception as error:  # noqa: BLE001 - 统一转换为 HTTP 语义
        _handle_error(error)
        raise
    items = await order_service.list_order_items(db, order.id)
    return _order_payload(order, items)


@router.get(
    "/{order_id}/logistics",
    response_model=LogisticsResponse,
    summary="查询订单物流",
    dependencies=[Depends(require_permission("order:read"))],
)
async def get_logistics(
    order_id: UUID, db: DBSession, current_user: CurrentUser
):
    try:
        info = await order_service.query_logistics(
            db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            order_id=order_id,
        )
    except LogisticsUnavailable as error:
        # 供应商异常对外统一为 502，不泄露供应商报文。
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=str(error)
        ) from error
    except Exception as error:  # noqa: BLE001 - 订单不存在/无权限
        _handle_error(error)
        raise
    return {
        "order_id": order_id,
        "order_no": info.order_no,
        "carrier": info.carrier,
        "tracking_no": info.tracking_no,
        "status": info.status,
        "raw_status": info.raw_status,
        "status_recognized": info.status_recognized,
        "events": info.events,
    }
