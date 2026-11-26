from typing import Annotated
from uuid import UUID

from app.api.deps import DBSession
from app.core.security import decode_access_token
from app.models.tenant import Tenant
from app.models.user import User
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select

# OAuth2PasswordBearer: 负责提取 Bearer Token。
# oauth2_scheme: 后续作为 FastAPI Depends 依赖使用。
oauth2_scheme = OAuth2PasswordBearer(
    # 告诉 Swagger 登录接口在哪里。
    tokenUrl="/api/v1/auth/login",
)


async def get_current_user(
    db: DBSession,
    token: str = Depends(oauth2_scheme),
):
    """验证 JWT 并获取当前登录用户。"""
    # 1. 验证 JWT 签名、有效期和必要字段
    payload = decode_access_token(token)

    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效或已过期的 Token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 2. 解析用户 UUID 和租户 UUID
    try:
        user_id = UUID(payload["sub"])
        tenant_id = UUID(payload["tenant_id"])
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token 身份信息无效",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 3. 查询用户，同时检查所属租户是否启用
    statement = (
        select(User)
        .join(
            Tenant,
            User.tenant_id == Tenant.id,
        )
        .where(
            User.id == user_id,
            User.tenant_id == tenant_id,
            User.is_active.is_(True),
            Tenant.is_active.is_(True),
        )
    )

    result = await db.execute(statement)
    user = result.scalar_one_or_none()

    # 4. 用户不存在、已停用或租户已停用
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户不存在或账号已停用",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 5. 返回当前用户
    return user


# 公共依赖类型别名：所有需要"当前登录用户"的路由统一从这里导入
# 写法用 Annotated，避免 B008（不要在参数默认值里调用函数）
CurrentUser = Annotated[User, Depends(get_current_user)]
