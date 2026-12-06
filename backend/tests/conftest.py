# 导入数据库 fixture 和认证相关 fixture
pytest_plugins = [
    "tests.fixtures.database",
    "tests.fixtures.auth",
    "tests.fixtures.checkpointer",
]
