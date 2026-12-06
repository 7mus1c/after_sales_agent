import pytest_asyncio

from app.agents.checkpointer import create_checkpointer
from app.core.config import settings


@pytest_asyncio.fixture(loop_scope="function")
async def postgres_checkpointer():
    """每个测试独立的 PostgreSQL Checkpointer（事件循环隔离）。"""

    resources = await create_checkpointer(settings.TEST_DATABASE_URL)
    try:
        yield resources.saver
    finally:
        await resources.aclose()
