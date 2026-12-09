import os

import pytest

from app.core.config import settings

# 导入数据库 fixture 和认证相关 fixture
pytest_plugins = [
    "tests.fixtures.database",
    "tests.fixtures.auth",
    "tests.fixtures.checkpointer",
]


@pytest.fixture(autouse=True, scope="session")
def disable_langsmith_tracing():
    """测试不向外部 LangSmith 上传任何数据（避免泄漏与配额噪声）。"""

    os.environ["LANGSMITH_TRACING"] = "false"
    original = settings.LANGSMITH_TRACING
    settings.LANGSMITH_TRACING = False
    yield
    settings.LANGSMITH_TRACING = original
