"""Checkpoint 写入执行权 fencing 的确定性并发测试。

使用真实 PostgreSQL、真实 AsyncPostgresSaver 子类、独立连接池与两个
独立 Graph 实例，验证：
1. 旧 Worker 被接管后不能覆盖新 Worker 的 Checkpoint；
2. Checkpoint 写事务与接管 UPDATE 通过 AgentRun 行锁串行化；
3. 进程被 kill 后数据库锁自动释放，新 Worker 可以接管；
4. 审批恢复与崩溃恢复使用同一套 fencing；
5. 不同 Run 的 thread 不会互相阻塞。
"""

import asyncio
import os
import subprocess
import sys
import textwrap
from datetime import timedelta

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableLambda
from sqlalchemy import func, select, update

from app.agents.checkpoint_fence import (
    FencedAsyncPostgresSaver,
    checkpoint_fence,
)
from app.agents.ticket_agent.application import run_ticket_agent
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.core.config import settings
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval
from app.services import agent_run_service, approval_service
from app.services.tool_execution_service import StaleExecutionLease, execute_once
from app.workers import agent_runs

from tests.fixtures.database import TestSessionLocal
from tests.test_worker_crash_recovery import (
    LEASE_A,
    _claim,
    _claim_recovery,
    _config,
    _crash_tasks,
    _expire,
    _list_tickets_call,
    _new_checkpointer,
    _pause_at_interrupt,
    _run_status,
    _submit,
)

RUNS_URL = "/api/v1/agent/runs"


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(agent_runs, "LEASE_OWNER", LEASE_A)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def _force_expired_deadline(run_id):
    """在拿锁之前把 deadline 置为过去，避免扫描前的 UPDATE 被行锁阻塞。"""

    async with TestSessionLocal.begin() as db:
        await db.execute(
            update(AgentRun)
            .where(AgentRun.id == run_id)
            .values(
                deadline_at=func.clock_timestamp() - timedelta(seconds=1)
            )
        )


async def _scan_expired():
    """只执行超时扫描，不先更新 deadline（用于验证 SKIP LOCKED）。"""

    async with TestSessionLocal.begin() as db:
        await agent_run_service.expire_runs(db)


class BlockedAnswerModel:
    """第一次返回 Tool Call，第二次阻塞后返回旧 Worker 的迟到答案。"""

    def __init__(
        self,
        first: AIMessage,
        blocked: asyncio.Event,
        release: asyncio.Event,
        stale_answer: str = "A 的迟到答案",
    ):
        self.first = first
        self.blocked = blocked
        self.release = release
        self.stale_answer = stale_answer
        self.invocation_count = 0

    def bind_tools(self, tools):
        async def fake_response(prompt_value):
            self.invocation_count += 1
            if self.invocation_count == 1:
                return self.first
            self.blocked.set()
            await self.release.wait()
            return AIMessage(content=self.stale_answer)

        return RunnableLambda(func=lambda prompt_value: None, afunc=fake_response)


class GatedModel:
    """在指定调用次数阻塞，释放后返回预设回答。"""

    def __init__(
        self,
        responses,
        block_at: int,
        blocked: asyncio.Event,
        release: asyncio.Event | None = None,
    ):
        self.responses = list(responses)
        self.block_at = block_at
        self.blocked = blocked
        self.release = release
        self.invocation_count = 0

    def bind_tools(self, tools):
        async def fake_response(prompt_value):
            self.invocation_count += 1
            if self.invocation_count == self.block_at:
                self.blocked.set()
                if self.release is None:
                    await asyncio.Event().wait()
                else:
                    await self.release.wait()
            return self.responses.pop(0)

        return RunnableLambda(func=lambda prompt_value: None, afunc=fake_response)


class GuardBarrierSaver(FencedAsyncPostgresSaver):
    """在拿到 AgentRun 共享锁之后暂停，用于验证写事务与接管串行化。"""

    def __init__(self, conn, reached: asyncio.Event, release: asyncio.Event):
        super().__init__(conn)
        self.reached = reached
        self.release = release

    async def _assert_fence(self, conn, config, fence):
        await super()._assert_fence(conn, config, fence)
        self.reached.set()
        await self.release.wait()


def _exception_chain(exc: BaseException) -> str:
    parts: list[str] = []
    current: BaseException | None = exc
    while current is not None:
        parts.append(f"{type(current).__name__}: {current}")
        current = current.__cause__ or current.__context__
    return " | ".join(parts)


def _latest_messages_content(snapshot) -> list[str]:
    contents = []
    for message in snapshot.values.get("messages", []):
        content = getattr(message, "content", "")
        if isinstance(content, str) and content:
            contents.append(content)
    return contents


# ---------------------------------------------------------------------------
# 场景 1-7：旧 Worker 被接管后不能覆盖新 Worker 的 Checkpoint
# ---------------------------------------------------------------------------


async def test_old_worker_cannot_overwrite_checkpoint_after_takeover(
    client, test_token, test_user
):
    """A 阻塞时 B 恢复同一 thread；释放 A 后其 Checkpoint 写入必须被拒绝。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    original_thread_id = run.thread_id
    original_attempt = run.attempt

    resources_a = await _new_checkpointer()
    blocked = asyncio.Event()
    release = asyncio.Event()
    model_a = BlockedAnswerModel(_list_tickets_call("tc-fence-old"), blocked, release)
    graph_a = build_ticket_agent_graph(model_a, checkpointer=resources_a.saver)
    context_a = agent_runs._build_context(run)
    task_a = asyncio.create_task(
        run_ticket_agent(
            graph_a,
            run.message,
            context_a,
            run_id=run.id,
            attempt=run.attempt,
            event_session_factory=TestSessionLocal,
            thread_id=agent_run_service.langgraph_thread_id(run),
        )
    )
    try:
        await asyncio.wait_for(blocked.wait(), timeout=10)
        # Checkpoint 写入与模型阻塞是并发发生的：较慢的 runner 上读取可能
        # 早于写入完成，这里做有界轮询而不是单次断言，避免时序假失败。
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while True:
            snapshot = await graph_a.aget_state(_config(run))
            if snapshot.next == ("agent",):
                break
            assert loop.time() < deadline, (
                f"Checkpoint 未在超时前写入: {snapshot.next}"
            )
            await asyncio.sleep(0.05)

        # 模拟超时接管：execution_token 递增，Run 进入 recovering。
        await _expire(run_id)
        recovering = await _run_status(run_id)
        assert recovering.status == AgentRunStatus.RECOVERING
        assert recovering.execution_token == run.execution_token + 1

        # B 使用新连接池和新 Graph 恢复同一 thread。
        resources_b = await _new_checkpointer()
        try:
            model_b = _model_with([AIMessage(content="B 恢复完成")])
            graph_b = build_ticket_agent_graph(
                model_b, checkpointer=resources_b.saver
            )
            task = await _claim_recovery(LEASE_A)
            await agent_runs.recover_task(graph_b, task, 30)
        finally:
            await resources_b.aclose()

        completed = await _run_status(run_id)
        assert completed.status == AgentRunStatus.COMPLETED
        assert completed.result == "B 恢复完成"
        assert completed.attempt == original_attempt
        assert completed.thread_id == original_thread_id

        # 释放 A 的模型调用：A 尝试写入自己的迟到 Checkpoint，必须失败。
        release.set()
        stale_error = None
        try:
            await asyncio.wait_for(task_a, timeout=20)
        except Exception as exc:  # noqa: BLE001 - 需要把原始异常作为证据
            stale_error = exc
        finally:
            if not task_a.done():
                task_a.cancel()
                await asyncio.gather(task_a, return_exceptions=True)

        # 无论 LangGraph 直接抛出还是包装异常，最终 Checkpoint 必须是 B 的。
        resources_c = await _new_checkpointer()
        try:
            graph_c = build_ticket_agent_graph(
                _model_with([]), checkpointer=resources_c.saver
            )
            final_snapshot = await graph_c.aget_state(_config(run))
        finally:
            await resources_c.aclose()

        contents = _latest_messages_content(final_snapshot)
        assert "B 恢复完成" in contents
        assert "A 的迟到答案" not in contents
        assert not final_snapshot.next
        # 只保证“最终状态没被覆盖”不够：必须证明 A 的迟到写入真的被
        # fencing 拒绝，而不是恰好没有写出或写出后又失败在别处。
        assert stale_error is not None, "旧 Worker 的迟到 Checkpoint 写入没有被拒绝"
        chain = _exception_chain(stale_error)
        assert "StaleCheckpointFence" in chain or "执行权已失效" in chain

        # 旧 Worker 的工具业务写入仍然被 execution_token 拒绝。
        async with TestSessionLocal() as db:
            with pytest.raises(StaleExecutionLease):
                await execute_once(
                    db,
                    tenant_id=test_user["tenant_id"],
                    run_id=run.id,
                    attempt=run.attempt,
                    tool_call_id="tc-fence-old-write",
                    tool_name="create_ticket_tool",
                    arguments={},
                    action=lambda db, args, commit: None,
                    execution_fence=(
                        run.id,
                        run.attempt,
                        run.execution_token,
                    ),
                )
            await db.rollback()
    finally:
        release.set()
        if not task_a.done():
            task_a.cancel()
            await asyncio.gather(task_a, return_exceptions=True)
        await resources_a.aclose()


def _model_with(responses):
    from tests.agents.ticket_agent.conftest import FakeChatModel

    return FakeChatModel(responses)


# ---------------------------------------------------------------------------
# 场景 2-5：Checkpoint 写事务与接管 UPDATE 的串行化
# ---------------------------------------------------------------------------


async def test_checkpoint_write_guard_serializes_with_takeover(
    client, test_token
):
    """写事务持有 AgentRun 共享锁时，超时扫描不能完成接管；提交后才能接管。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    # 先置为过期，后续扫描只做 SELECT FOR UPDATE SKIP LOCKED，不更新 deadline。
    await _force_expired_deadline(run_id)
    resources = await _new_checkpointer()
    reached = asyncio.Event()
    allow_write = asyncio.Event()
    model_blocked = asyncio.Event()
    saver = GuardBarrierSaver(resources.pool, reached, allow_write)
    model = GatedModel([AIMessage(content="不应写入")], block_at=1, blocked=model_blocked)
    graph = build_ticket_agent_graph(model, checkpointer=saver)
    context = agent_runs._build_context(run)
    task = asyncio.create_task(
        run_ticket_agent(
            graph,
            run.message,
            context,
            run_id=run.id,
            attempt=run.attempt,
            event_session_factory=TestSessionLocal,
            thread_id=agent_run_service.langgraph_thread_id(run),
        )
    )
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)

        # 写事务持有 FOR SHARE 时，expire_runs 使用 SKIP LOCKED 跳过该 Run。
        await _scan_expired()
        still_running = await _run_status(run_id)
        assert still_running.status == AgentRunStatus.RUNNING
        assert still_running.execution_token == run.execution_token
        assert await _crash_tasks(run_id) == []

        # 放行 Checkpoint 写事务；Graph 随后进入模型调用并阻塞。
        allow_write.set()
        await asyncio.wait_for(model_blocked.wait(), timeout=10)

        # 写事务已提交，第二次扫描才能接管并递增令牌。
        await _scan_expired()
        recovering = await _run_status(run_id)
        await _scan_expired()
        recovering = await _run_status(run_id)
        assert recovering.status == AgentRunStatus.RECOVERING
        assert recovering.execution_token == run.execution_token + 1
        assert len(await _crash_tasks(run_id)) == 1
    finally:
        allow_write.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await resources.aclose()


# ---------------------------------------------------------------------------
# 场景 8：进程退出后数据库互斥资源释放
# ---------------------------------------------------------------------------

_LOCK_HOLDER = textwrap.dedent(
    """
    import asyncio
    import sys
    import psycopg

    async def main():
        dsn, run_id = sys.argv[1], sys.argv[2]
        conn = await psycopg.AsyncConnection.connect(dsn, autocommit=False)
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT 1 FROM agent_runs WHERE id = %s FOR SHARE", (run_id,)
            )
            await cur.fetchone()
        print("LOCKED", flush=True)
        await asyncio.Event().wait()

    asyncio.run(main())
    """
)


async def test_killed_lock_holder_releases_database_lock(client, test_token):
    """持有共享行锁的进程被 SIGKILL 后，PostgreSQL 自动释放锁，新 Worker 可接管。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    await _force_expired_deadline(run_id)
    dsn = settings.TEST_DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    proc = subprocess.Popen(
        [sys.executable, "-c", _LOCK_HOLDER, dsn, str(run_id)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=os.getcwd(),
    )
    try:
        assert proc.stdout is not None
        ready = proc.stdout.readline().strip()
        assert ready == "LOCKED", proc.stderr.read() if proc.stderr else ""

        # 共享锁存在时，扫描跳过该 Run，不会错误地递增令牌。
        await _scan_expired()
        locked_run = await _run_status(run_id)
        assert locked_run.status == AgentRunStatus.RUNNING
        assert locked_run.execution_token == run.execution_token

        proc.kill()
        proc.wait(timeout=10)

        # 连接断开后 PostgreSQL 回滚事务并释放行锁，下一次扫描即可接管。
        for _ in range(100):
            await _scan_expired()
            current = await _run_status(run_id)
            if current.status == AgentRunStatus.RECOVERING:
                break
            await asyncio.sleep(0.05)
        recovered = await _run_status(run_id)
        assert recovered.status == AgentRunStatus.RECOVERING
        assert recovered.execution_token == run.execution_token + 1
        assert len(await _crash_tasks(run_id)) == 1
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


# ---------------------------------------------------------------------------
# 场景 9：审批恢复使用同一套 Checkpoint fencing
# ---------------------------------------------------------------------------


async def test_approval_recovery_is_checkpoint_fenced(
    client, test_token, test_user, test_agent
):
    """审批恢复执行中被取消：迟到 Checkpoint 写入被同一 fencing 拒绝。"""

    run_id, _ = await _pause_at_interrupt(client, test_token, "tc-fence-approval")
    # 审批恢复需要从数据库读取最新状态。
    async with TestSessionLocal() as db:
        approval = await db.scalar(
            select(Approval).where(Approval.run_id == run_id)
        )
    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=test_user["tenant_id"],
            approver_id=test_agent["id"],
            approval_id=approval.id,
        )

    task = await _claim_recovery(LEASE_A)
    assert task.kind == "approval"

    resources = await _new_checkpointer()
    blocked = asyncio.Event()
    release = asyncio.Event()
    # 审批恢复会先执行工具，再调用模型；第一次模型调用就阻塞。
    model = GatedModel(
        [AIMessage(content="审批恢复的迟到答案")],
        block_at=1,
        blocked=blocked,
        release=release,
    )
    graph = build_ticket_agent_graph(model, checkpointer=resources.saver)
    recover_task = asyncio.create_task(agent_runs.recover_task(graph, task, 30))
    try:
        await asyncio.wait_for(blocked.wait(), timeout=15)
        # 恢复执行中取消 Run：execution_token 递增，恢复任务被取消。
        async with TestSessionLocal() as db:
            await agent_run_service.cancel_run(
                db,
                test_user["tenant_id"],
                test_user["id"],
                run_id,
            )
        release.set()
        await asyncio.wait_for(recover_task, timeout=20)
    finally:
        release.set()
        if not recover_task.done():
            recover_task.cancel()
            await asyncio.gather(recover_task, return_exceptions=True)
        await resources.aclose()

    cancelled = await _run_status(run_id)
    assert cancelled.status == AgentRunStatus.CANCELLED

    resources_c = await _new_checkpointer()
    try:
        graph_c = build_ticket_agent_graph(
            _model_with([]), checkpointer=resources_c.saver
        )
        snapshot = await graph_c.aget_state(_config(cancelled))
    finally:
        await resources_c.aclose()
    assert "审批恢复的迟到答案" not in _latest_messages_content(snapshot)


# ---------------------------------------------------------------------------
# 场景 10：不同 Run 的 thread 不互相阻塞
# ---------------------------------------------------------------------------


async def test_different_threads_do_not_block_each_other(client, test_token):
    """Run1 的 Checkpoint 写事务持锁时，Run2 的 Checkpoint 写入仍可完成。"""

    await _submit(client, test_token, "线程一")
    run1 = await _claim()
    await _submit(client, test_token, "线程二")
    run2 = await _claim()
    assert run1.id != run2.id

    resources1 = await _new_checkpointer()
    resources2 = await _new_checkpointer()
    reached = asyncio.Event()
    release = asyncio.Event()
    barrier_saver = GuardBarrierSaver(resources1.pool, reached, release)
    graph1 = build_ticket_agent_graph(_model_with([]), checkpointer=barrier_saver)
    graph2 = build_ticket_agent_graph(
        _model_with([]), checkpointer=resources2.saver
    )

    state = {
        "messages": [HumanMessage(content="线程状态")],
        "intent": None,
        "ticket_id": None,
        "task_status": "pending",
        "error": None,
    }

    async def write_run1():
        with checkpoint_fence(
            run_id=run1.id,
            attempt=run1.attempt,
            execution_token=run1.execution_token,
            thread_id=agent_run_service.langgraph_thread_id(run1),
        ):
            await graph1.aupdate_state(_config(run1), state, as_node="agent")

    task1 = asyncio.create_task(write_run1())
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)
        # Run1 的写事务仍被屏障阻塞时，Run2 的写入不应等待。
        with checkpoint_fence(
            run_id=run2.id,
            attempt=run2.attempt,
            execution_token=run2.execution_token,
            thread_id=agent_run_service.langgraph_thread_id(run2),
        ):
            await asyncio.wait_for(
                graph2.aupdate_state(_config(run2), state, as_node="agent"),
                timeout=10,
            )
        snapshot2 = await graph2.aget_state(_config(run2))
        assert snapshot2 is not None and snapshot2.values["messages"]
        assert not task1.done()
    finally:
        release.set()
        if not task1.done():
            await asyncio.gather(task1, return_exceptions=True)
        await resources1.aclose()
        await resources2.aclose()
