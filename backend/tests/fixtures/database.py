import pytest_asyncio
from app.core.config import settings
from app.db.session import get_db
from app.main import app
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

# 独立的测试数据库 Engine
# NullPool：禁用连接池。pytest-asyncio 每个测试用独立的事件循环，
# 池中复用的连接会绑定到旧循环导致 "attached to a different loop" 报错；
# 每次现建现用连接则天然属于当前循环，规避此问题。
# fail closed：测试配置缺失时立即报错，而不是连到错误的数据库。
if not settings.TEST_DATABASE_URL:
    raise RuntimeError(
        "缺少 TEST_DATABASE_URL：请在测试环境显式配置（生产服务无需此配置）。"
    )

test_engine = create_async_engine(
    settings.TEST_DATABASE_URL,
    echo=False,
    poolclass=NullPool,
)

# 测试数据库 Session 工厂
TestSessionLocal = async_sessionmaker(
    bind=test_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


# 测试环境的数据库依赖
async def override_get_db():
    async with TestSessionLocal() as session:
        yield session


# FastAPI 测试客户端
@pytest_asyncio.fixture
async def client():
    app.dependency_overrides[get_db] = override_get_db

    transport = ASGITransport(app=app)

    try:
        async with AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as test_client:
            yield test_client
    finally:
        # 恢复默认依赖依赖
        app.dependency_overrides.pop(get_db, None)
