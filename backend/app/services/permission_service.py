from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.user_role import UserRole


async def get_user_permissions(
    db: AsyncSession,
    user_id: UUID,
    tenant_id: UUID,
) -> set[str]:
    """获取用户的所有权限。"""

    # 查询用户的所有权限
    statement = (
        select(Permission.code)
        .join(
            RolePermission,
            Permission.id == RolePermission.permission_id,
        )
        .join(
            Role,
            Role.id == RolePermission.role_id,
        )
        .join(
            UserRole,
            Role.id == UserRole.role_id,
        )
        .where(
            UserRole.user_id == user_id,
            UserRole.tenant_id == tenant_id,
            Role.tenant_id == tenant_id,
        )
        .distinct()
    )

    result = await db.execute(statement)

    return set(result.scalars().all())
