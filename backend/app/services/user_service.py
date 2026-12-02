from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password, verify_password
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.user import UserLoginRequest, UserRegisterRequest


async def get_active_user(
    db: AsyncSession, user_id: UUID, tenant_id: UUID
) -> User | None:
    """按 ID 查找指定租户中的用户，只有用户和租户都启用时才返回。"""

    return await db.scalar(
        select(User)
        .join(Tenant, User.tenant_id == Tenant.id)
        .where(
            User.id == user_id,
            User.tenant_id == tenant_id,
            User.is_active.is_(True),
            Tenant.is_active.is_(True),
        )
    )


async def register_user(db: AsyncSession, data: UserRegisterRequest) -> User:
    """注册用户"""

    async with db.begin():
        # 1. 根据租户业务编码查询租户
        tenant_statement = select(Tenant).where(Tenant.code == data.tenant_code)
        # 执行查询
        tenant_result = await db.execute(tenant_statement)
        # 提取查询结果
        tenant = tenant_result.scalar_one_or_none()

        # 校验租户是否存在且是否激活
        if tenant is None:
            raise ValueError("租户不存在")

        if not tenant.is_active:
            raise ValueError("租户已停用")

        # 2. 检查当前租户下用户名是否重复
        username_statement = select(User).where(
            User.tenant_id == tenant.id, User.username == data.username
        )

        username_result = await db.execute(username_statement)
        # 提取查询结果
        username = username_result.scalar_one_or_none()

        if username is not None:
            raise ValueError("用户名已被注册")

        # 3. 检查当前租户下邮箱是否重复
        email_statement = select(User).where(
            User.tenant_id == tenant.id, User.email == data.email
        )

        email_result = await db.execute(email_statement)
        # 提取查询结果
        email = email_result.scalar_one_or_none()

        if email is not None:
            raise ValueError("邮箱已被注册")

        # 4. 对原始密码进行加密存储
        hashed_password = hash_password(data.password)

        # 5. 创建 ORM 用户对象
        user = User(
            tenant_id=tenant.id,
            username=data.username,
            email=data.email,
            password=hashed_password,
            is_active=True,
        )

        # 6. 提交事务
        db.add(user)
        # 将 INSERT 发送给数据库，并获取数据库生成的字段
        await db.flush()

    # 正常退出事务后自动提交
    return user


async def authenticate_user(db: AsyncSession, data: UserLoginRequest) -> User:
    """验证用户登录凭证。"""

    # 1. 构建查询语句
    statement = (
        select(User)
        .join(Tenant, User.tenant_id == Tenant.id)
        .where(
            User.username == data.username,
            Tenant.code == data.tenant_code,
        )
    )

    result = await db.execute(statement)
    user = result.scalar_one_or_none()
    # 2. 校验用户是否存在
    if user is None:
        raise ValueError("用户名或密码错误")
    # 3. 校验用户密码是否正确
    if not verify_password(data.password, user.password):
        raise ValueError("用户名或密码错误")

    # 4. 验证通过返回用户对象
    return user
