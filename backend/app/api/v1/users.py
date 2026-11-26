from app.api.dependencies.auth import CurrentUser
from app.api.dependencies.permission import require_permission
from app.schemas.user import UserInfoResponse
from fastapi import APIRouter, Depends

router = APIRouter(
    prefix="/users",
    tags=["用户管理"],
)


@router.get(
    "/me",
    response_model=UserInfoResponse,
    summary="获取当前登录用户信息",
)
async def get_me(
    current_user: CurrentUser,
):
    """获取当前 Token 对应的用户信息。"""

    return current_user


@router.get(
    "/test-ticket-read",
    summary="测试阅读权限",
    dependencies=[Depends(require_permission("ticket:read"))],
)
async def test_ticket_read():
    """测试阅读权限。"""

    return {
        "message": "Permission granted",
        "permission": "ticket:read",
    }


@router.get(
    "/test-ticket-delete",
    summary="测试删除权限",
    dependencies=[Depends(require_permission("ticket:delete"))],
)
async def test_ticket_delete():
    """测试删除权限。"""

    return {
        "message": "Permission granted",
        "permission": "ticket:delete",
    }
