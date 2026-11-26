from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant import Tenant


async def get_tenant_by_code(
    db: AsyncSession,
    code: str,
) -> Tenant | None:
    """
    根据租户编码查询租户。

    Args:
        db: 当前请求的数据库 Session
        code: 租户唯一编码

    Returns:
        查询到的 Tenant 对象；不存在则返回 None
    """

    # 构建查询语句
    statement = select(Tenant).where(Tenant.code == code)

    # 执行查询，返回单个结果
    result = await db.execute(statement)

    # 获取单个 ORM 对象
    return result.scalar_one_or_none()


async def create_tenant(
    db: AsyncSession,
    name: str,
    code: str,
) -> Tenant:
    """
    创建租户。

    Args:
        db: 当前请求的数据库 Session
        name: 租户显示名称
        code: 租户唯一编码

    Returns:
        创建后的 Tenant 对象
    """

    async with db.begin():
        # 创建 ORM 对象
        tenant = Tenant(
            name=name,
            code=code,
            is_active=True,
        )

        # 将对象加入 Session
        db.add(tenant)

        # 将 INSERT SQL 发送给数据库
        await db.flush()

        # 返回新创建的租户对象
        return tenant
