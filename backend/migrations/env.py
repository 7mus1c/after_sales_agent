import asyncio
import os
from logging.config import fileConfig

# 导入所有 ORM 模型，确保表注册到 Base.metadata
import app.models  # noqa: F401
from alembic import context
from app.core.config import settings
from app.db.base import Base
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

# Alembic Config 对象
config = context.config

# 使用项目统一配置中的数据库连接地址
database_url = os.getenv(
    "ALEMBIC_DATABASE_URL",
    settings.DATABASE_URL,
)

config.set_main_option(
    "sqlalchemy.url",
    database_url.replace("%", "%%"),
)

# 配置日志
if config.config_file_name is not None:
    fileConfig(config.config_file_name)


# 告诉 Alembic 去哪里读取 ORM 模型
target_metadata = Base.metadata

# 临时诊断：确认 Alembic 实际加载的 ORM 表
print("\n========== Alembic Metadata Debug ==========")

print("Base module:", Base.__module__)

print("Metadata object ID:", id(target_metadata))

print("Registered tables:")
for table_name in sorted(target_metadata.tables):
    print(" -", table_name)

print("Total tables:", len(target_metadata.tables))

print("============================================\n")


def run_migrations_offline() -> None:
    """离线模式：不建立实际数据库连接。"""

    url = config.get_main_option("sqlalchemy.url")

    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        # 检查字段类型变化
        compare_type=True,
        # 检查数据库默认值变化
        compare_server_default=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """使用已经建立的数据库连接执行迁移。"""

    # 配置 Alembic 使用当前数据库连接和 ORM Metadata
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )

    # 由 Alembic 统一管理迁移事务
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """创建异步数据库引擎并执行迁移。"""

    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        # 迁移执行时不复用连接池
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """在线模式：连接 PostgreSQL 执行迁移。"""

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
