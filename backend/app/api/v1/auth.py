from app.api.deps import DBSession
from app.core.security import create_access_token
from app.schemas.user import (
    TokenResponse,
    UserLoginRequest,
    UserRegisterRequest,
    UserRegisterResponse,
)
from app.services.user_service import authenticate_user, register_user
from fastapi import APIRouter, HTTPException, status
from sqlalchemy.exc import IntegrityError

router = APIRouter(
    prefix="/auth",
    tags=["认证"],
)


@router.post(
    "/register",
    response_model=UserRegisterResponse,
    status_code=201,
    summary="用户注册",
)
async def register(request: UserRegisterRequest, db: DBSession):
    """用户注册接口。"""
    try:
        user = await register_user(db, request)
        return user
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


@router.post(
    "/login",
    response_model=TokenResponse,
    status_code=200,
    summary="用户登录",
)
async def login(request: UserLoginRequest, db: DBSession):
    """用户登录接口。"""
    try:
        user = await authenticate_user(db, request)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc

    access_token = create_access_token(
        user_id=str(user.id), tenant_id=str(user.tenant_id)
    )
    return TokenResponse(access_token=access_token)
