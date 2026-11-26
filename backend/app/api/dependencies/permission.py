from app.api.dependencies.auth import CurrentUser
from app.api.deps import DBSession
from app.services.permission_service import get_user_permissions
from fastapi import HTTPException, status


def require_permission(permission: str):
    """
    创建权限校验依赖。

    用户拥有指定权限时放行，否则返回 403。
    """

    async def check_permission(
        db: DBSession,
        current_user: CurrentUser,
    ) -> None:
        """
        创建权限校验依赖。

        用户拥有指定权限时放行，否则返回 403。
        """

        user_permissions = await get_user_permissions(
            db,
            user_id=current_user.id,
            tenant_id=current_user.tenant_id,
        )

        if permission not in user_permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="权限不足",
            )

        return current_user

    return check_permission
