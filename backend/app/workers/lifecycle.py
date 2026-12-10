"""Worker 优雅退出统一实现。

所有 Worker（agent_runs / knowledge_ingestion / outbox / after_sales）共用：

1. 收到 SIGTERM / SIGINT 后立即停止领取新任务；
2. 尽可能等待当前任务完成（受 ``WORKER_SHUTDOWN_GRACE_SECONDS`` 约束）；
3. 超时后取消当前任务，交由租约过期与崩溃恢复机制接管（取消 == 崩溃，
   既有恢复语义不变：fencing token / execution_token 校验保证旧执行无法写回）；
4. 退出路径统一完成：心跳停止、指标服务关闭、连接池释放、OTel Provider 刷新。

关键不变量：
- 不改变任何业务状态机语义，只控制"何时停止领取、何时放弃当前任务"；
- 重复投递 / 重复退款等副作用安全性由既有事务与幂等设计保证，
  优雅退出不会绕过它们；
- Windows 不支持 add_signal_handler，直接在事件循环上安装会抛错；
  此时退化为 KeyboardInterrupt 行为，不影响容器（Linux）部署。
"""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Coroutine
from enum import Enum

from app.core.config import settings

logger = logging.getLogger(__name__)

# SIGTERM 默认被注册为按编号命名，这里统一使用语义名。
_SIGNAL_NAMES = {signal.SIGTERM: "SIGTERM", signal.SIGINT: "SIGINT"}


class GracefulShutdown:
    """单进程优雅退出协调器。"""

    def __init__(self, grace_seconds: float | None = None) -> None:
        self._event = asyncio.Event()
        self._grace_seconds = (
            settings.WORKER_SHUTDOWN_GRACE_SECONDS
            if grace_seconds is None
            else grace_seconds
        )
        self._installed = False

    # ------------------------------------------------------------------
    # 信号安装
    # ------------------------------------------------------------------
    def install(self) -> None:
        """在当前事件循环上安装 SIGTERM / SIGINT 处理器。"""

        if self._installed:
            return
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.request)
            except NotImplementedError:  # pragma: no cover - 平台差异
                logger.warning(
                    "当前平台不支持 add_signal_handler(%s)，退化为默认行为。",
                    _SIGNAL_NAMES.get(sig, sig),
                )
        self._installed = True

    def request(self) -> None:
        """标记收到退出信号；幂等，可被信号处理器直接调用。"""

        if not self._event.is_set():
            logger.info("收到退出信号，Worker 开始优雅退出。")
        self._event.set()

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    @property
    def requested(self) -> bool:
        """是否已收到退出信号（主循环据此停止领取新任务）。"""

        return self._event.is_set()

    @property
    def grace_seconds(self) -> float:
        return self._grace_seconds

    async def wait(self, timeout: float) -> None:
        """等待退出信号或超时；用于空闲轮询的可中断 sleep。"""

        try:
            await asyncio.wait_for(self._event.wait(), timeout)
        except TimeoutError:
            return

    # ------------------------------------------------------------------
    # 任务收尾
    # ------------------------------------------------------------------
    async def drain(self, coro: Coroutine) -> "tuple[DrainOutcome, object]":
        """执行当前任务并按退出信号约束收尾。

        - 信号未到达：任务正常完成，返回 COMPLETED；
        - 信号到达且任务在宽限期内完成：返回 (COMPLETED, result)；
        - 信号到达且超时：取消任务，返回 (TIMEOUT, None)。
        """

        task = asyncio.create_task(coro)
        waiter = asyncio.create_task(self._event.wait())
        done, _ = await asyncio.wait(
            {task, waiter}, return_when=asyncio.FIRST_COMPLETED
        )

        if task in done:
            waiter.cancel()
            # 任务自身失败需要向上传播，交由 Worker 既有异常处理逻辑处理。
            return DrainOutcome.COMPLETED, task.result()

        # 信号先到：给当前任务一个有限的宽限期。
        logger.info("等待当前任务完成（宽限期 %.1fs）。", self._grace_seconds)
        waiter.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), self._grace_seconds)
        except TimeoutError:
            logger.warning(
                "优雅退出宽限期（%.1fs）耗尽，取消当前任务；"
                "未完成的任务交由租约过期与恢复机制接管。",
                self._grace_seconds,
            )
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return DrainOutcome.TIMEOUT, None
        return DrainOutcome.COMPLETED, task.result()


class DrainOutcome(Enum):
    """drain() 的收尾结果。"""

    COMPLETED = "completed"
    TIMEOUT = "timeout"
