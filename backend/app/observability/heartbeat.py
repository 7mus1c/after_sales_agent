"""Worker 独立心跳任务。

主循环在执行长任务（普通 Run、崩溃恢复、审批恢复）期间无法回到循环顶部，
如果只在每轮循环里 ``beat()``，超过健康阈值后正常运行的 Worker 会被判定失活。
这里用独立的 asyncio Task 周期性更新健康状态与 Prometheus 指标：

- 启动后立即更新一次心跳；
- 心跳任务与业务任务相互独立，业务卡住不影响心跳；
- 心跳任务内部异常只记录日志，不向上抛出，也不会导致 Worker 退出；
- Worker 退出时取消任务，并把存活指标置 0。
"""

from __future__ import annotations

import asyncio
import logging

from app.core.config import settings
from app.observability.health import WorkerHealth
from app.observability.metrics import mark_worker_heartbeat

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 5.0


class HeartbeatLoop:
    """周期性心跳：同时更新 WorkerHealth 与 Prometheus 指标。"""

    def __init__(
        self,
        health: WorkerHealth,
        *,
        interval_seconds: float | None = None,
    ) -> None:
        self._health = health
        self._interval_seconds = float(
            interval_seconds
            if interval_seconds is not None
            else settings.OBSERVABILITY_WORKER_HEARTBEAT_INTERVAL_SECONDS
        )
        self._task: asyncio.Task | None = None

    @property
    def interval_seconds(self) -> float:
        return self._interval_seconds

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def beat(self) -> None:
        """更新一次心跳；任何异常都在这里被吞掉。"""

        try:
            self._health.beat()
            mark_worker_heartbeat()
        except Exception:  # noqa: BLE001 - 心跳失败不得影响业务
            logger.debug("Worker 心跳更新失败", exc_info=True)

    async def start(self) -> None:
        """立即心跳一次并启动后台任务；重复调用是安全的。"""

        self.beat()
        if self.running:
            return
        self._task = asyncio.create_task(self._run(), name="worker-heartbeat")

    async def stop(self) -> None:
        """取消心跳任务并标记 Worker 不再存活。"""

        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - 退出阶段失败不影响退出
                logger.debug("Worker 心跳任务退出异常", exc_info=True)
        try:
            mark_worker_heartbeat(alive=False)
        except Exception:  # noqa: BLE001
            pass

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._interval_seconds)
                self.beat()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 心跳异常不终止任务
                logger.debug("Worker 心跳任务异常，继续运行", exc_info=True)
