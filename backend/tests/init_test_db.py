"""初始化测试数据库：按 ORM 模型元数据创建全部表。

用法：uv run python tests/init_test_db.py
"""

import asyncio

from sqlalchemy.ext.asyncio import create_async_engine

import app.models  # noqa: F401

# settings: 读取 .env 里的数据库连接配置（含 TEST_DATABASE_URL）
# Base: 所有 ORM 模型的声明基类，其 metadata 收集了全部表结构
from app.core.config import settings
from app.db.base import Base


async def main():
    # 创建指向测试数据库的异步引擎（与业务库隔离，避免污染开发数据）
    engine = create_async_engine(
        settings.TEST_DATABASE_URL,
        echo=True,  # 打印执行的 SQL，便于调试
    )

    async with engine.begin() as connection:
        # begin() 开启事务并自动提交；run_sync 在同步上下文中执行 DDL
        # create_all 按 Base.metadata 中注册的所有模型建表（已存在则跳过）
        await connection.run_sync(Base.metadata.create_all)

    # 释放连接池资源
    await engine.dispose()

    print("Test database tables created successfully")


if __name__ == "__main__":
    asyncio.run(main())
