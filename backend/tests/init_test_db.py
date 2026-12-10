"""初始化测试数据库：按 ORM 模型元数据创建全部表。

用法：uv run python tests/init_test_db.py
"""

import asyncio

import app.models  # noqa: F401

# settings: 读取 .env 里的数据库连接配置（含 TEST_DATABASE_URL）
# Base: 所有 ORM 模型的声明基类，其 metadata 收集了全部表结构
from app.core.config import settings
from app.db.base import Base
from sqlalchemy.ext.asyncio import create_async_engine


async def main():
    # fail closed：未配置测试库地址时直接报错，绝不退回业务库建表。
    if not settings.TEST_DATABASE_URL:
        raise SystemExit(
            "缺少 TEST_DATABASE_URL：请在 .env 或环境中显式配置测试数据库地址。"
        )

    # 创建指向测试数据库的异步引擎（与业务库隔离，避免污染开发数据）
    engine = create_async_engine(
        settings.TEST_DATABASE_URL,
        echo=True,  # 打印执行的 SQL，便于调试
    )

    async with engine.begin() as connection:
        # 知识库切片使用 pgvector；测试库同样必须先启用扩展。
        await connection.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
        # begin() 开启事务并自动提交；run_sync 在同步上下文中执行 DDL
        # create_all 按 Base.metadata 中注册的所有模型建表（已存在则跳过）
        await connection.run_sync(Base.metadata.create_all)

    # 释放连接池资源
    await engine.dispose()

    print("Test database tables created successfully")


if __name__ == "__main__":
    asyncio.run(main())
