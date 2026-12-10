from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings

# 创建异步数据库引擎，负责管理 PostgreSQL 连接池
engine = create_async_engine(
    settings.DATABASE_URL,
    # 开发期打印 SQL（DEBUG=true）；生产环境保持 False，避免噪声与信息泄漏
    echo=settings.DEBUG,
    pool_pre_ping=True,  # 使用连接前检查连接是否有效
)

# 创建 AsyncSession 工厂
AsyncSessionLocal = async_sessionmaker(
    # 数据库引擎
    bind=engine,
    # 开启异步会话
    class_=AsyncSession,
    # 提交事务后，不自动让 ORM 对象的属性过期。
    # 在异步项目中，这样可以减少提交后访问属性时触发隐式数据库查询的问题。
    expire_on_commit=False,
    # 开启异步会话，不自动刷新会话中的对象
    autoflush=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI 数据库依赖。

    每次请求创建一个独立的 AsyncSession，
    请求结束后自动关闭 Session。
    """
    async with AsyncSessionLocal() as session:
        yield session
