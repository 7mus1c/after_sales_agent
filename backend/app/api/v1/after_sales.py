"""退款、换货、投诉的 REST API。

所有接口都通过 Service 执行租户与用户权限校验；
幂等键优先取 Idempotency-Key 请求头，缺省时按请求内容派生稳定键。
"""

import hashlib
import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status

from app.api.dependencies.auth import CurrentUser
from app.api.dependencies.permission import require_permission
from app.api.deps import DBSession
from app.schemas.after_sales import (
    ComplaintActionResponse,
    ComplaintCreate,
    ComplaintEscalate,
    ComplaintResponse,
    ExchangeCreate,
    ExchangeResponse,
    RefundCreate,
    RefundResponse,
)
from app.services import complaint_service, exchange_service, refund_service

router = APIRouter(tags=["售后服务"])


def _derive_key(prefix: str, payload: dict) -> str:
    body = json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False)
    return f"{prefix}-{hashlib.sha256(body.encode('utf-8')).hexdigest()[:48]}"


def _handle_error(error: Exception) -> None:
    if isinstance(error, PermissionError):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(error)
        )
    if isinstance(error, ValueError):
        message = str(error)
        # 幂等键冲突、状态冲突统一返回 409；其余业务校验返回 400。
        conflict = isinstance(
            error,
            (refund_service.RefundConflict, exchange_service.ExchangeConflict),
        ) or "已用于另一" in message
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
                if conflict
                else status.HTTP_400_BAD_REQUEST
            ),
            detail=message,
        )
    raise error


@router.post(
    "/refunds",
    response_model=RefundResponse,
    status_code=status.HTTP_201_CREATED,
    summary="创建退款申请",
    dependencies=[Depends(require_permission("refund:create"))],
)
async def create_refund(
    data: RefundCreate,
    db: DBSession,
    current_user: CurrentUser,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    key = idempotency_key or _derive_key(
        "refund", data.model_dump(mode="json")
    )
    try:
        return await refund_service.create_refund(
            db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            order_id=data.order_id,
            amount=data.amount,
            reason=data.reason,
            idempotency_key=key,
            # API 创建不直接出款：同一事务内生成业务审批，等待人工审批入口。
            request_approval=True,
        )
    except Exception as error:  # noqa: BLE001 - 统一转换为 HTTP 语义
        _handle_error(error)
        raise


@router.get(
    "/refunds/{refund_id}",
    response_model=RefundResponse,
    summary="查询退款详情",
    dependencies=[Depends(require_permission("refund:read"))],
)
async def get_refund(
    refund_id: UUID, db: DBSession, current_user: CurrentUser
):
    try:
        return await refund_service.get_refund(
            db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            refund_id=refund_id,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(error)
        ) from error
    except PermissionError as error:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(error)
        ) from error


@router.get(
    "/refunds",
    response_model=list[RefundResponse],
    summary="查询退款列表",
    dependencies=[Depends(require_permission("refund:read"))],
)
async def list_refunds(
    db: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
):
    return await refund_service.list_refunds(
        db,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/exchanges",
    response_model=ExchangeResponse,
    status_code=status.HTTP_201_CREATED,
    summary="创建换货申请",
    dependencies=[Depends(require_permission("exchange:create"))],
)
async def create_exchange(
    data: ExchangeCreate,
    db: DBSession,
    current_user: CurrentUser,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    key = idempotency_key or _derive_key(
        "exchange", data.model_dump(mode="json")
    )
    try:
        return await exchange_service.create_exchange(
            db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            order_id=data.order_id,
            sku=data.sku,
            target_product_id=data.target_product_id,
            target_sku=data.target_sku,
            quantity=data.quantity,
            reason=data.reason,
            idempotency_key=key,
            # API 创建不预留库存：审批通过后由售后 Worker 执行。
            request_approval=True,
        )
    except Exception as error:  # noqa: BLE001
        _handle_error(error)
        raise


@router.get(
    "/exchanges/{exchange_id}",
    response_model=ExchangeResponse,
    summary="查询换货详情",
    dependencies=[Depends(require_permission("exchange:read"))],
)
async def get_exchange(
    exchange_id: UUID, db: DBSession, current_user: CurrentUser
):
    try:
        return await exchange_service.get_exchange(
            db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            exchange_id=exchange_id,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(error)
        ) from error
    except PermissionError as error:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(error)
        ) from error


@router.post(
    "/complaints",
    response_model=ComplaintResponse,
    status_code=status.HTTP_201_CREATED,
    summary="创建投诉",
    dependencies=[Depends(require_permission("complaint:create"))],
)
async def create_complaint(
    data: ComplaintCreate, db: DBSession, current_user: CurrentUser
):
    try:
        return await complaint_service.create_complaint(
            db,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            title=data.title,
            description=data.description,
            level=data.level,
            order_id=data.order_id,
            ticket_id=data.ticket_id,
        )
    except Exception as error:  # noqa: BLE001
        _handle_error(error)
        raise


@router.get(
    "/complaints/{complaint_id}",
    response_model=ComplaintResponse,
    summary="查询投诉详情",
    dependencies=[Depends(require_permission("complaint:read"))],
)
async def get_complaint(
    complaint_id: UUID, db: DBSession, current_user: CurrentUser
):
    try:
        return await complaint_service.get_complaint(
            db, tenant_id=current_user.tenant_id, complaint_id=complaint_id
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(error)
        ) from error


@router.get(
    "/complaints",
    response_model=list[ComplaintResponse],
    summary="查询投诉列表",
    dependencies=[Depends(require_permission("complaint:read"))],
)
async def list_complaints(
    db: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
):
    return await complaint_service.list_complaints(
        db,
        tenant_id=current_user.tenant_id,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/complaints/{complaint_id}/escalate",
    response_model=ComplaintResponse,
    summary="升级投诉",
    dependencies=[Depends(require_permission("complaint:update"))],
)
async def escalate_complaint(
    complaint_id: UUID,
    data: ComplaintEscalate,
    db: DBSession,
    current_user: CurrentUser,
):
    try:
        return await complaint_service.escalate_complaint(
            db,
            tenant_id=current_user.tenant_id,
            complaint_id=complaint_id,
            actor_id=current_user.id,
            reason=data.reason,
            new_level=data.new_level,
        )
    except ValueError as error:
        _handle_error(error)
        raise


@router.get(
    "/complaints/{complaint_id}/actions",
    response_model=list[ComplaintActionResponse],
    summary="查询投诉操作审计",
    dependencies=[Depends(require_permission("complaint:read"))],
)
async def list_complaint_actions(
    complaint_id: UUID, db: DBSession, current_user: CurrentUser
):
    await complaint_service.get_complaint(
        db, tenant_id=current_user.tenant_id, complaint_id=complaint_id
    )
    return await complaint_service.list_actions(
        db, tenant_id=current_user.tenant_id, complaint_id=complaint_id
    )
