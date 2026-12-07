"""LangGraph Checkpoint 写入的执行权 fencing。

业务侧的 ``execution_token`` 只能保护 AgentRun / ToolExecution / RunEvent
等业务表，不能阻止旧 Worker 继续向同一个 LangGraph thread 写 Checkpoint。
本模块把执行权校验放进 Checkpoint 写入的同一个数据库事务，解决
“检查之后、写入之前被接管”的竞态。

核心机制：
1. ``checkpoint_fence()`` 在当前异步任务上下文中绑定本次执行的
   (run_id, attempt, execution_token, thread_id)。
2. ``FencedAsyncPostgresSaver`` 在每次 ``aput`` / ``aput_writes`` 时打开
   一个事务，先对 ``agent_runs`` 执行 ``SELECT ... FOR SHARE`` 校验令牌，
   然后在同一个事务里执行 LangGraph 自带的 Checkpoint SQL。
3. ``FOR SHARE`` 与接管事务的 ``UPDATE agent_runs SET execution_token=...``
   冲突：只要本次 Checkpoint 事务还在进行，接管就无法提交；接管提交后，
   旧令牌的后续写入会读到新令牌并立即失败。
4. 锁只存在于单个 Checkpoint 写事务内，进程被 kill 时 PostgreSQL 自动
   回滚并释放，不需要额外的租约或后台清理。

锁顺序：AgentRun → Checkpoint 表。接管/工具/完成事务均为
AgentRun → RecoveryTask → ToolExecution/业务表，没有反向加锁，不会成环。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

# 执行权有效状态：正常执行、崩溃恢复、审批恢复。
FENCE_ALLOWED_STATUSES = ("running", "recovering", "waiting_approval")

# 只读取一行并加共享行锁；不修改业务行。
# thread_id 必须与 Run 派生的 LangGraph thread 完全一致，防止拿 A Run 的
# 令牌去写 B thread。
FENCE_SQL = """
SELECT 1
FROM agent_runs
WHERE id = %s
  AND attempt = %s
  AND execution_token = %s
  AND status = ANY(%s)
  AND (thread_id || '-a' || attempt::text) = %s
FOR SHARE
"""


class StaleCheckpointFence(RuntimeError):
    """Checkpoint 执行权已失效：旧 Worker 不能继续推进同一个 Graph thread。"""


@dataclass(frozen=True)
class ExecutionFence:
    """一次 Graph 执行在 Checkpoint 写入时需要证明的身份。"""

    run_id: UUID
    attempt: int
    execution_token: int
    thread_id: str


_CURRENT_FENCE: ContextVar[ExecutionFence | None] = ContextVar(
    "langgraph_checkpoint_execution_fence", default=None
)


@contextmanager
def checkpoint_fence(
    *,
    run_id: UUID,
    attempt: int,
    execution_token: int,
    thread_id: str,
):
    """在 with 块内为当前任务绑定 Checkpoint 执行权。"""

    token = _CURRENT_FENCE.set(
        ExecutionFence(
            run_id=run_id,
            attempt=attempt,
            execution_token=execution_token,
            thread_id=thread_id,
        )
    )
    try:
        yield
    finally:
        _CURRENT_FENCE.reset(token)


def bind_checkpoint_fence(
    *,
    run_id: UUID,
    attempt: int,
    execution_token: int,
    thread_id: str,
) -> Token:
    """手动绑定执行权，返回用于 reset 的 token（供事件流入口使用）。"""

    return _CURRENT_FENCE.set(
        ExecutionFence(
            run_id=run_id,
            attempt=attempt,
            execution_token=execution_token,
            thread_id=thread_id,
        )
    )


def reset_checkpoint_fence(token: Token) -> None:
    """解除当前任务绑定的执行权。"""

    _CURRENT_FENCE.reset(token)


def current_checkpoint_fence() -> ExecutionFence | None:
    """返回当前任务绑定的执行权；同步聊天等场景为 None。"""

    return _CURRENT_FENCE.get()


class FencedAsyncPostgresSaver(AsyncPostgresSaver):
    """在官方 AsyncPostgresSaver 的写事务内增加执行权校验。

    不复制 LangGraph 的 Checkpoint SQL：校验和写入通过同一个 psycopg
    事务完成，实际 SQL 仍由官方 ``AsyncPostgresSaver`` 执行。
    """

    @asynccontextmanager
    async def _guarded_connection(self) -> AsyncIterator[AsyncConnection]:
        """获取一个由本模块控制事务的连接。"""

        if isinstance(self.conn, AsyncConnectionPool):
            async with self.conn.connection() as conn:
                yield conn
        else:
            # from_conn_string / 单连接模式：调用方已经持有唯一连接。
            yield self.conn

    async def _assert_fence(
        self,
        conn: AsyncConnection,
        config: dict[str, Any],
        fence: ExecutionFence,
    ) -> None:
        """在 Checkpoint 写事务内锁定 Run 并校验执行权。"""

        thread_id = (config.get("configurable") or {}).get("thread_id")
        if thread_id != fence.thread_id:
            raise StaleCheckpointFence(
                "Checkpoint 线程与执行权绑定的 thread_id 不一致。"
            )
        async with conn.cursor() as cur:
            await cur.execute(
                FENCE_SQL,
                (
                    fence.run_id,
                    fence.attempt,
                    fence.execution_token,
                    list(FENCE_ALLOWED_STATUSES),
                    fence.thread_id,
                ),
            )
            if await cur.fetchone() is None:
                raise StaleCheckpointFence(
                    "Checkpoint 执行权已失效，拒绝覆盖新 Worker 的恢复状态。"
                )

    async def aput(
        self,
        config,
        checkpoint,
        metadata,
        new_versions,
    ):
        fence = current_checkpoint_fence()
        if fence is None:
            # 同步聊天等没有 AgentRun 的调用保持官方行为。
            return await super().aput(config, checkpoint, metadata, new_versions)

        async with self._guarded_connection() as conn:
            async with conn.transaction():
                await self._assert_fence(conn, config, fence)
                # 用同一个连接构造一次性 saver，让官方 SQL 加入当前事务。
                writer = AsyncPostgresSaver(conn=conn, serde=self.serde)
                return await writer.aput(
                    config, checkpoint, metadata, new_versions
                )

    async def aput_writes(
        self,
        config,
        writes,
        task_id,
        task_path: str = "",
    ) -> None:
        fence = current_checkpoint_fence()
        if fence is None:
            return await super().aput_writes(
                config, writes, task_id, task_path
            )

        async with self._guarded_connection() as conn:
            async with conn.transaction():
                await self._assert_fence(conn, config, fence)
                writer = AsyncPostgresSaver(conn=conn, serde=self.serde)
                await writer.aput_writes(config, writes, task_id, task_path)
