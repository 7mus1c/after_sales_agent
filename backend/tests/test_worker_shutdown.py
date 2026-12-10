"""Worker 优雅退出（8.22）生命周期单元测试。

覆盖：
- SIGTERM / SIGINT 安装与幂等 request；
- drain：信号前完成 / 信号后宽限期内完成 / 宽限期超时取消；
- 取消语义：任务协程收到 CancelledError（对应崩溃恢复接管）；
- Worker 主循环在收到信号后停止领取新任务。
"""

import asyncio
import os
import signal

import pytest

from app.workers.lifecycle import DrainOutcome, GracefulShutdown


async def test_initial_state_not_requested():
    shutdown = GracefulShutdown(grace_seconds=1)
    assert shutdown.requested is False


async def test_request_is_idempotent():
    shutdown = GracefulShutdown(grace_seconds=1)
    shutdown.request()
    shutdown.request()
    assert shutdown.requested is True


async def test_wait_returns_after_timeout_without_signal():
    shutdown = GracefulShutdown(grace_seconds=1)
    # 未收到信号时 wait 应该在超时后返回，而不是挂死
    await asyncio.wait_for(shutdown.wait(0.05), timeout=1)
    assert shutdown.requested is False


async def test_wait_interrupted_by_request():
    shutdown = GracefulShutdown(grace_seconds=1)
    asyncio.get_running_loop().call_later(0.05, shutdown.request)
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(shutdown.wait(10), timeout=2)
    elapsed = asyncio.get_running_loop().time() - started
    assert shutdown.requested is True
    assert elapsed < 1


@pytest.mark.skipif(
    os.name != "posix", reason="add_signal_handler 仅在 Unix 可用"
)
async def test_install_handles_sigterm():
    shutdown = GracefulShutdown(grace_seconds=1)
    shutdown.install()
    os.kill(os.getpid(), signal.SIGTERM)
    # 信号处理器在事件循环回调中执行：等待实际送达
    for _ in range(10):
        await asyncio.sleep(0.01)
        if shutdown.requested:
            break
    assert shutdown.requested is True


async def test_drain_completes_when_no_signal():
    shutdown = GracefulShutdown(grace_seconds=5)

    async def task():
        await asyncio.sleep(0.01)
        return 42

    outcome, result = await shutdown.drain(task())
    assert outcome == DrainOutcome.COMPLETED
    assert result == 42
    assert shutdown.requested is False


async def test_drain_propagates_task_exception():
    shutdown = GracefulShutdown(grace_seconds=5)

    async def task():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await shutdown.drain(task())


async def test_drain_waits_for_completion_after_signal():
    """信号先到，但任务在宽限期内完成：返回 COMPLETED 与结果。"""

    shutdown = GracefulShutdown(grace_seconds=2)
    finished = asyncio.Event()

    async def task():
        # 信号到达后再工作一小段时间
        await asyncio.sleep(0.1)
        finished.set()
        return "done"

    async def send_signal():
        await asyncio.sleep(0.02)
        shutdown.request()

    results = await asyncio.gather(shutdown.drain(task()), send_signal())
    outcome, result = results[0]
    assert shutdown.requested is True
    assert finished.is_set()
    assert outcome == DrainOutcome.COMPLETED
    assert result == "done"


async def test_drain_timeout_cancels_task():
    """宽限期耗尽：任务被取消（CancelledError），返回 TIMEOUT。

    被取消的任务等价于崩溃：租约过期与恢复机制按既有语义接管。
    """

    shutdown = GracefulShutdown(grace_seconds=0.1)
    cancelled = asyncio.Event()

    async def task():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def send_signal():
        await asyncio.sleep(0.02)
        shutdown.request()

    results = await asyncio.wait_for(
        asyncio.gather(shutdown.drain(task()), send_signal()), timeout=5
    )
    outcome, _ = results[0]
    assert outcome == DrainOutcome.TIMEOUT
    assert cancelled.is_set()


async def test_worker_loop_stops_claiming_after_signal():
    """模拟 Worker 主循环：信号到达后不再领取新任务。"""

    shutdown = GracefulShutdown(grace_seconds=1)
    claimed: list[int] = []

    async def send_signal():
        await asyncio.sleep(0.05)
        shutdown.request()

    async def worker_loop():
        counter = 0
        while not shutdown.requested:
            counter += 1
            claimed.append(counter)
            outcome, processed = await shutdown.drain(_process(counter))
            if outcome == DrainOutcome.TIMEOUT:
                return
            if processed == 0:
                await shutdown.wait(0.02)

    async def _process(n: int):
        await asyncio.sleep(0.01)
        return 1  # 每轮都处理到任务

    await asyncio.wait_for(
        asyncio.gather(worker_loop(), send_signal()), timeout=5
    )
    assert shutdown.requested is True
    # 信号后循环退出：领取次数被限制（而不是无限增长）
    assert 1 <= len(claimed) <= 50
