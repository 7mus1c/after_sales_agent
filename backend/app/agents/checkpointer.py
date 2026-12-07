"""PostgreSQL Checkpointer 的创建与释放。

API 进程和独立的 Worker 进程各自创建一份连接池；两者共享同一张
checkpoint 表，因此审批暂停后换一个 Worker 也能恢复原 Graph。

setup() 只在进程启动时执行一次，不在每次 Run 执行时重复建表。
"""

from dataclasses import dataclass

from psycopg_pool import AsyncConnectionPool

from app.agents.checkpoint_fence import FencedAsyncPostgresSaver
from app.core.config import settings


def _psycopg_dsn(database_url: str) -> str:
    """把 SQLAlchemy 的 asyncpg DSN 转成 psycopg 使用的 DSN。"""

    return database_url.replace("postgresql+asyncpg://", "postgresql://")


@dataclass
class CheckpointerResources:
    """Checkpointer 及其连接池，应用关闭时一起释放。"""

    saver: FencedAsyncPostgresSaver
    pool: AsyncConnectionPool

    async def aclose(self) -> None:
        await self.pool.close()


async def create_checkpointer(
    database_url: str | None = None,
) -> CheckpointerResources:
    """打开连接池并完成一次 checkpoint 表初始化。"""

    pool = AsyncConnectionPool(
        conninfo=_psycopg_dsn(database_url or settings.DATABASE_URL),
        min_size=1,
        max_size=10,
        open=False,
        # Checkpointer 自己管理事务；setup 需要 autocommit 才能执行
        # CREATE INDEX CONCURRENTLY。
        kwargs={"autocommit": True, "prepare_threshold": 0},
    )
    await pool.open()
    # 使用带执行权 fencing 的官方 saver 子类：Checkpoint 写入与
    # execution_token 校验在同一个事务内完成。
    saver = FencedAsyncPostgresSaver(pool)
    try:
        await saver.setup()
    except Exception:
        # setup 失败时必须关闭已经打开的连接池，避免启动失败后泄漏连接。
        await pool.close()
        raise
    return CheckpointerResources(saver=saver, pool=pool)
