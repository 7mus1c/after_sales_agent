import pytest


@pytest.mark.asyncio
async def test_health(client):
    """
    测试health API。
    """
    response = await client.get("/health")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_database_connection(client):
    """
    测试数据库连接是否成功。
    """
    from app.db.session import get_db
    from app.main import app
    from sqlalchemy import text

    # 获取测试环境替换后的数据库依赖
    override = app.dependency_overrides[get_db]

    async for db in override():
        result = await db.execute(text("SELECT current_database()"))
        database_name = result.scalar()

        assert database_name == "after_sales_agent_test"


@pytest.mark.asyncio
async def test_me_without_token(client):
    response = await client.get("/api/v1/users/me")

    assert response.status_code == 401
