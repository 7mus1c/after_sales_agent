"""第十四章：LangGraph PostgreSQL Checkpoint 与 Worker 崩溃恢复。

全部测试使用真实 PostgreSQL、真实 AsyncPostgresSaver 与独立 Session，
不只 Mock Checkpointer。覆盖：
5.1 跨连接池持久化；
5.2 普通 Worker 崩溃后从中间 Checkpoint 恢复；
5.3 工具业务事务已提交但下一个 Checkpoint 未保存的故障窗口；
5.4 Graph 已完成但 Run 未写回；
5.5 恢复任务租约过期、fencing token 接管；
5.6 崩溃时停在 interrupt 的审批兼容与恢复后再次中断；
5.7 终态、Checkpoint 缺失/读取失败、迟到写回与最大重试次数。
"""

import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda
from sqlalchemy import func, select, update

from app.agents.checkpointer import create_checkpointer
from app.agents.ticket_agent.approval_gate import run_side_effect_tool
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.agents.ticket_agent.application import run_ticket_agent
from app.core.config import settings
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.recovery_task import RecoveryTask, RecoveryTaskKind, RecoveryTaskStatus
from app.models.ticket import Ticket
from app.models.tool_execution import ToolExecution, ToolExecutionStatus
from app.schemas.ticket import TicketCreate
from app.services import (
    agent_run_service,
    approval_service,
    recovery_task_service,
    ticket_service,
    tool_execution_service,
)
from app.services.tool_execution_service import StaleExecutionLease
from app.workers import agent_runs

from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"
LEASE_A = "crash-worker-a"
LEASE_B = "crash-worker-b"


# ---------------------------------------------------------------------------
# 工具函数与测试模型
# ---------------------------------------------------------------------------


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _create_ticket_call(tool_call_id="tc-crash-create"):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": tool_call_id,
                "name": "create_ticket_tool",
                "args": {"title": "崩溃恢复工单", "description": "合成输入"},
            }
        ],
    )


def _list_tickets_call(tool_call_id="tc-crash-list"):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": tool_call_id,
                "name": "list_tickets_tool",
                "args": {},
            }
        ],
    )


class BlockingGapModel:
    """第二次模型调用时进入确定性屏障，用于模拟 Worker 在节点执行中退出。

    第一次调用返回预设的 Tool Call；第二次调用先 set(gate) 再永久等待，
    测试可以在此时取消执行协程。取消前，Graph 已经保存了 tools 节点之后的
    Checkpoint（snapshot.next == ("agent",)），因此恢复会从该状态继续。
    """

    def __init__(self, first: AIMessage, gate: asyncio.Event):
        self.first = first
        self.gate = gate
        self.invocation_count = 0
        self.bound_tools = []

    def bind_tools(self, tools):
        self.bound_tools = tools

        async def fake_response(prompt_value):
            self.invocation_count += 1
            if self.invocation_count == 1:
                return self.first
            self.gate.set()
            await asyncio.Event().wait()

        return RunnableLambda(func=lambda prompt_value: None, afunc=fake_response)


class RaisingModel:
    """一被调用就抛出异常，用于证明恢复收尾不会重新调用模型。"""

    def __init__(self):
        self.invocation_count = 0
        self.bound_tools = []

    def bind_tools(self, tools):
        self.bound_tools = tools

        async def fake_response(prompt_value):
            self.invocation_count += 1
            raise AssertionError("不应重新调用模型")

        return RunnableLambda(func=lambda prompt_value: None, afunc=fake_response)


class FailingGraph:
    """只实现 aget_state 的假 Graph，用于模拟 Checkpoint 读取失败。"""

    async def aget_state(self, config):
        raise RuntimeError("checkpoint store unavailable")


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(agent_runs, "LEASE_OWNER", LEASE_A)


async def _submit(client, token, message="创建工单"):
    response = await client.post(RUNS_URL, json={"message": message}, headers=_auth(token))
    assert response.status_code == 202, response.text
    return UUID(response.json()["run_id"])


async def _claim(timeout_seconds: int = 30):
    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, timeout_seconds)
    assert run is not None
    return run


async def _new_checkpointer():
    return await create_checkpointer(settings.TEST_DATABASE_URL)


def _config(run: AgentRun):
    return {
        "configurable": {
            "thread_id": agent_run_service.langgraph_thread_id(run),
        }
    }


async def _wait_for_next(graph, run: AgentRun, expected, timeout: float = 5.0):
    """等待 Graph 的当前 Checkpoint 落到期望的下一节点。

    LangGraph 的 Checkpoint 写入是后台异步完成的，节点内刚触发屏障时
    ``aget_state`` 仍可能读到上一个超级步；这里做有限轮询，避免把「写入
    延迟」误判成「恢复点错误」，测试本身仍然严格校验最终状态。
    """

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        snapshot = await graph.aget_state(_config(run))
        if snapshot.next == expected or loop.time() >= deadline:
            return snapshot
        await asyncio.sleep(0.02)


async def _tickets(tenant_id) -> list[Ticket]:
    async with TestSessionLocal() as db:
        return list(
            (
                await db.scalars(select(Ticket).where(Ticket.tenant_id == tenant_id))
            ).all()
        )


async def _executions(run_id) -> list[ToolExecution]:
    async with TestSessionLocal() as db:
        return list(
            (
                await db.scalars(
                    select(ToolExecution).where(ToolExecution.run_id == run_id)
                )
            ).all()
        )


async def _crash_tasks(run_id) -> list[RecoveryTask]:
    async with TestSessionLocal() as db:
        return list(
            (
                await db.scalars(
                    select(RecoveryTask).where(
                        RecoveryTask.run_id == run_id,
                        RecoveryTask.kind == RecoveryTaskKind.CRASH,
                    )
                )
            ).all()
        )


async def _expire(run_id):
    """把 Run 的 deadline 推到过去并执行一次超时扫描。"""

    async with TestSessionLocal.begin() as db:
        await db.execute(
            update(AgentRun)
            .where(AgentRun.id == run_id)
            .values(deadline_at=func.clock_timestamp() - timedelta(seconds=1))
        )
        await agent_run_service.expire_runs(db)


async def _claim_recovery(owner: str, lease_seconds: int = 60):
    async with TestSessionLocal.begin() as db:
        task = await recovery_task_service.claim_next_task(
            db, lease_owner=owner, lease_seconds=lease_seconds
        )
    assert task is not None
    return task


async def _expire_task_lease(task_id):
    async with TestSessionLocal() as db:
        task = await db.get(RecoveryTask, task_id)
        task.lease_expires_at = await db.scalar(
            select(func.clock_timestamp() - timedelta(seconds=1))
        )
        await db.commit()


async def _write_after_tools_checkpoint(run: AgentRun, tool_call_id: str):
    """写入 tools 节点执行后的 Checkpoint，使恢复从 agent 节点继续。"""

    resources = await _new_checkpointer()
    try:
        graph = build_ticket_agent_graph(_model_with([]), checkpointer=resources.saver)
        await graph.aupdate_state(
            _config(run),
            {
                "messages": [
                    HumanMessage(content=run.message),
                    _list_tickets_call(tool_call_id),
                    ToolMessage(
                        content='{"success": true, "tickets": [], "total": 0}',
                        tool_call_id=tool_call_id,
                    ),
                ],
                "intent": None,
                "ticket_id": None,
                "task_status": "running",
                "error": None,
            },
            as_node="tools",
        )
        snapshot = await graph.aget_state(_config(run))
        assert snapshot.next == ("agent",)
    finally:
        await resources.aclose()


async def _run_status(run_id) -> AgentRun:
    async with TestSessionLocal() as db:
        return await db.get(AgentRun, run_id)


async def _task_status(task_id) -> RecoveryTask:
    async with TestSessionLocal() as db:
        return await db.get(RecoveryTask, task_id)


# ---------------------------------------------------------------------------
# 5.1 Checkpoint 跨连接池持久化
# ---------------------------------------------------------------------------


async def test_checkpoint_survives_new_connection_pool(client, test_token):
    """关闭 Checkpointer A 的连接池后，B 仍能读到同一 thread 的完整状态。"""

    resources_a = await _new_checkpointer()
    run = None
    try:
        run_id = await _submit(client, test_token)
        run = await _claim()
        assert run.id == run_id
        graph_a = build_ticket_agent_graph(
            _model_with([_create_ticket_call()]), checkpointer=resources_a.saver
        )
        await agent_runs.execute_run(graph_a, run, 30)

        snapshot_a = await graph_a.aget_state(_config(run))
        assert snapshot_a.next == ("tools",)
        assert len(snapshot_a.interrupts) == 1
    finally:
        await resources_a.aclose()

    resources_b = await _new_checkpointer()
    try:
        graph_b = build_ticket_agent_graph(
            _model_with([]), checkpointer=resources_b.saver
        )
        snapshot_b = await graph_b.aget_state(_config(run))
        assert snapshot_b.next == snapshot_a.next
        assert len(snapshot_b.interrupts) == 1
        assert snapshot_b.interrupts[0].value["tool_name"] == "create_ticket_tool"
        assert snapshot_b.values["messages"] == snapshot_a.values["messages"]
        history = [item async for item in graph_b.aget_state_history(_config(run))]
        assert len(history) >= 2
    finally:
        await resources_b.aclose()


def _model_with(responses):
    from tests.agents.ticket_agent.conftest import FakeChatModel

    return FakeChatModel(responses)


# ---------------------------------------------------------------------------
# 5.2 普通 Worker 崩溃恢复
# ---------------------------------------------------------------------------


async def test_worker_crash_resumes_from_intermediate_checkpoint(
    client, test_token
):
    """Worker 在第二次模型调用时退出：新 Worker 从 tools 之后的 Checkpoint 继续。"""

    resources = await _new_checkpointer()
    try:
        run_id = await _submit(client, test_token)
        run = await _claim()
        gate = asyncio.Event()
        model = BlockingGapModel(_list_tickets_call(), gate)
        graph = build_ticket_agent_graph(model, checkpointer=resources.saver)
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
        await asyncio.wait_for(gate.wait(), timeout=10)
        snapshot = await _wait_for_next(graph, run, ("agent",))
        assert snapshot.next == ("agent",)

        # 模拟进程被强制终止：取消执行协程，但不走 fail_run。
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert (await _run_status(run_id)).status == AgentRunStatus.RUNNING
        original_thread_id = run.thread_id
        original_attempt = run.attempt
    finally:
        await resources.aclose()

    await _expire(run_id)
    crashed = await _run_status(run_id)
    assert crashed.status == AgentRunStatus.RECOVERING
    tasks = await _crash_tasks(run_id)
    assert len(tasks) == 1

    resources_b = await _new_checkpointer()
    try:
        recovery_model = _model_with([AIMessage(content="从检查点恢复完成")])
        graph_b = build_ticket_agent_graph(
            recovery_model, checkpointer=resources_b.saver
        )
        task = await _claim_recovery(LEASE_A)
        await agent_runs.recover_task(graph_b, task, 30)
    finally:
        await resources_b.aclose()

    completed = await _run_status(run_id)
    assert completed.status == AgentRunStatus.COMPLETED
    assert completed.result == "从检查点恢复完成"
    # 原 attempt、原 thread_id 不变，没有创建新 Run。
    assert completed.attempt == original_attempt
    assert completed.thread_id == original_thread_id
    assert (await _task_status(tasks[0].id)).status == RecoveryTaskStatus.COMPLETED


# ---------------------------------------------------------------------------
# 5.3 工具副作用与 Checkpoint 故障窗口
# ---------------------------------------------------------------------------


async def _prepare_pre_tools_checkpoint(run: AgentRun, tool_call_id: str):
    """写入 tools 节点执行前的 Checkpoint，next 必须是 ("tools",)。"""

    resources = await _new_checkpointer()
    try:
        graph = build_ticket_agent_graph(_model_with([]), checkpointer=resources.saver)
        await graph.aupdate_state(
            _config(run),
            {
                "messages": [
                    HumanMessage(content=run.message),
                    _create_ticket_call(tool_call_id),
                ],
                "intent": None,
                "ticket_id": None,
                "task_status": "running",
                "error": None,
            },
            as_node="agent",
        )
        snapshot = await graph.aget_state(_config(run))
        assert snapshot.next == ("tools",)
    finally:
        await resources.aclose()


async def test_tool_commit_without_next_checkpoint_is_not_replayed(
    client, test_user, test_token, monkeypatch
):
    """业务事务已提交但下一个 Checkpoint 未保存：恢复必须回放结果而不是再写一次。"""

    monkeypatch.setattr(settings, "AGENT_APPROVAL_ENABLED", False)
    run_id = await _submit(client, test_token)
    run = await _claim()
    tool_call_id = "tc-gap-window"
    await _prepare_pre_tools_checkpoint(run, tool_call_id)

    # 模拟 tools 节点已经提交业务事务和 ToolExecution，但 Graph 还没来得及
    # 保存 tools 之后的 Checkpoint，Worker 就崩溃了。
    async def action(db, arguments, commit):
        ticket = await ticket_service.create_ticket(
            db=db,
            tenant_id=test_user["tenant_id"],
            customer_id=test_user["id"],
            data=TicketCreate(
                title=arguments["title"],
                description=arguments["description"],
                priority="medium",
            ),
            commit=commit,
        )
        return {
            "success": True,
            "ticket": {"id": str(ticket.id), "title": ticket.title},
        }

    context = TicketAgentContext(
        tenant_id=run.tenant_id,
        user_id=run.user_id,
        run_id=run.id,
        attempt=run.attempt,
        session_factory=TestSessionLocal,
        execution_token=run.execution_token,
    )
    output = await run_side_effect_tool(
        context,
        tool_name="create_ticket_tool",
        tool_call_id=tool_call_id,
        arguments={"title": "窗口工单", "description": "只应创建一次"},
        action=action,
    )
    assert output["success"] is True
    ticket_id = UUID(output["ticket"]["id"])
    assert len(await _tickets(test_user["tenant_id"])) == 1

    await _expire(run_id)
    assert (await _run_status(run_id)).status == AgentRunStatus.RECOVERING

    resources = await _new_checkpointer()
    try:
        model = _model_with([AIMessage(content="窗口恢复完成")])
        graph = build_ticket_agent_graph(model, checkpointer=resources.saver)
        task = await _claim_recovery(LEASE_A)
        await agent_runs.recover_task(graph, task, 30)
    finally:
        await resources.aclose()

    completed = await _run_status(run_id)
    assert completed.status == AgentRunStatus.COMPLETED
    assert completed.ticket_id == ticket_id
    # 工单与成功执行记录都只有一条：恢复回放了已持久化的工具结果。
    assert len(await _tickets(test_user["tenant_id"])) == 1
    executions = await _executions(run_id)
    assert len(executions) == 1
    assert executions[0].status == ToolExecutionStatus.SUCCEEDED
    assert executions[0].tool_call_id == tool_call_id


# ---------------------------------------------------------------------------
# 5.4 Graph 已完成但 Run 未写回
# ---------------------------------------------------------------------------


async def test_graph_completed_before_run_writeback_is_finalized_without_model(
    client, test_token
):
    """最终 Checkpoint 已保存、Run 未写回：直接收尾，不重新调用模型或工具。"""

    resources = await _new_checkpointer()
    try:
        run_id = await _submit(client, test_token)
        run = await _claim()
        final_model = _model_with([AIMessage(content="最终答案已生成")])
        graph = build_ticket_agent_graph(final_model, checkpointer=resources.saver)
        context = agent_runs._build_context(run)
        state = await run_ticket_agent(
            graph,
            run.message,
            context,
            run_id=run.id,
            attempt=run.attempt,
            event_session_factory=TestSessionLocal,
            thread_id=agent_run_service.langgraph_thread_id(run),
        )
        assert state["task_status"] == "completed"
        snapshot = await graph.aget_state(_config(run))
        assert not snapshot.next and not snapshot.interrupts
        # Run 仍然是 RUNNING：模拟 Worker 在写回前退出。
        assert (await _run_status(run_id)).status == AgentRunStatus.RUNNING
    finally:
        await resources.aclose()

    await _expire(run_id)
    resources_b = await _new_checkpointer()
    try:
        recovery_model = RaisingModel()
        graph_b = build_ticket_agent_graph(
            recovery_model, checkpointer=resources_b.saver
        )
        task = await _claim_recovery(LEASE_A)
        await agent_runs.recover_task(graph_b, task, 30)
    finally:
        await resources_b.aclose()

    completed = await _run_status(run_id)
    assert completed.status == AgentRunStatus.COMPLETED
    assert completed.result == "最终答案已生成"
    assert recovery_model.invocation_count == 0


# ---------------------------------------------------------------------------
# 5.5 RecoveryTask 租约过期与 fencing token 接管
# ---------------------------------------------------------------------------


async def test_expired_recovery_lease_is_taken_over_with_new_fencing_token(
    client, test_token, monkeypatch
):
    """恢复 Worker 退出后租约过期：新 Worker 递增令牌接管，旧写回被拒绝。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    # 制造一个可恢复的中间 Checkpoint：tools 节点已经完成，下一步是 agent。
    await _write_after_tools_checkpoint(run, "tc-lease-seed")

    await _expire(run_id)
    task_a = await _claim_recovery(LEASE_A, lease_seconds=30)
    assert task_a.fencing_token == 1
    await _expire_task_lease(task_a.id)

    task_b = await _claim_recovery(LEASE_B, lease_seconds=60)
    assert task_b.id == task_a.id
    assert task_b.fencing_token == 2
    assert task_b.attempts == 2

    # 旧 Worker 的令牌已失效：既不能完成任务，也不能写业务副作用。
    async with TestSessionLocal() as db:
        current = await db.get(RecoveryTask, task_a.id)
        assert not await recovery_task_service.complete_task(
            db, current, fencing_token=1, lease_owner=LEASE_A
        )
        await db.rollback()

    async with TestSessionLocal() as db:
        with pytest.raises(StaleExecutionLease):
            await tool_execution_service.execute_once(
                db,
                tenant_id=run.tenant_id,
                run_id=run.id,
                attempt=run.attempt,
                tool_call_id="tc-stale-execution",
                tool_name="create_ticket_tool",
                arguments={},
                action=lambda db, args, commit: None,
                execution_fence=(run.id, run.attempt, run.execution_token - 1),
            )
        await db.rollback()

    # 新 Worker 使用同一原 thread_id 完成恢复。
    monkeypatch.setattr(agent_runs, "LEASE_OWNER", LEASE_B)
    resources_b = await _new_checkpointer()
    try:
        model = _model_with([AIMessage(content="接管后完成")])
        graph_b = build_ticket_agent_graph(model, checkpointer=resources_b.saver)
        await agent_runs.recover_task(graph_b, task_b, 30)
    finally:
        await resources_b.aclose()

    completed = await _run_status(run_id)
    assert completed.status == AgentRunStatus.COMPLETED
    assert completed.result == "接管后完成"
    assert (await _task_status(task_a.id)).status == RecoveryTaskStatus.COMPLETED


# ---------------------------------------------------------------------------
# 5.6 审批兼容：崩溃时停在 interrupt
# ---------------------------------------------------------------------------


async def _pause_at_interrupt(client, token, tool_call_id):
    run_id = await _submit(client, token)
    run = await _claim()
    resources = await _new_checkpointer()
    try:
        graph = build_ticket_agent_graph(
            _model_with([_create_ticket_call(tool_call_id)]),
            checkpointer=resources.saver,
        )
        await agent_runs.execute_run(graph, run, 30)
    finally:
        await resources.aclose()
    return run_id, run


async def test_crash_at_pending_interrupt_returns_to_waiting_approval(
    client, test_token, test_user, test_agent
):
    """崩溃时审批仍 pending：恢复到 waiting_approval，绝不自动越过审批。"""

    run_id, run = await _pause_at_interrupt(client, test_token, "tc-crash-pending")

    # 模拟 Worker 在 pause_run 写回前退出：Run 退回 RUNNING，但 Checkpoint 已停在 interrupt。
    async with TestSessionLocal.begin() as db:
        await db.execute(
            update(AgentRun)
            .where(AgentRun.id == run_id)
            .values(status=AgentRunStatus.RUNNING)
        )

    await _expire(run_id)
    assert (await _run_status(run_id)).status == AgentRunStatus.RECOVERING

    resources = await _new_checkpointer()
    try:
        model = _model_with([AIMessage(content="不应执行")])
        graph = build_ticket_agent_graph(model, checkpointer=resources.saver)
        task = await _claim_recovery(LEASE_A)
        await agent_runs.recover_task(graph, task, 30)
    finally:
        await resources.aclose()

    waiting = await _run_status(run_id)
    assert waiting.status == AgentRunStatus.WAITING_APPROVAL
    assert model.invocation_count == 0
    assert await _tickets(test_user["tenant_id"]) == []
    assert (await _task_status(task.id)).status == RecoveryTaskStatus.COMPLETED

    # 审批通过后创建审批恢复任务，从同一 thread 继续并只创建一次工单。
    async with TestSessionLocal() as db:
        approval = await db.scalar(select(Approval).where(Approval.run_id == run_id))
    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=test_user["tenant_id"],
            approver_id=test_agent["id"],
            approval_id=approval.id,
        )

    resources_b = await _new_checkpointer()
    try:
        model = _model_with([AIMessage(content="审批后完成")])
        graph = build_ticket_agent_graph(model, checkpointer=resources_b.saver)
        approval_task = await _claim_recovery(LEASE_A)
        assert approval_task.kind == RecoveryTaskKind.APPROVAL
        await agent_runs.recover_task(graph, approval_task, 30)
    finally:
        await resources_b.aclose()

    completed = await _run_status(run_id)
    assert completed.status == AgentRunStatus.COMPLETED
    assert len(await _tickets(test_user["tenant_id"])) == 1


async def test_recovery_can_hit_another_interrupt(
    client, test_token, test_user
):
    """恢复完成后又请求新的高风险工具：再次进入 waiting_approval，不越过审批。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    await _write_after_tools_checkpoint(run, "tc-second-seed")

    await _expire(run_id)
    resources_b = await _new_checkpointer()
    try:
        # 恢复时模型请求第二次高风险工具调用，Graph 应再次暂停。
        model = _model_with([_create_ticket_call("tc-second-interrupt")])
        graph = build_ticket_agent_graph(model, checkpointer=resources_b.saver)
        task = await _claim_recovery(LEASE_A)
        await agent_runs.recover_task(graph, task, 30)
    finally:
        await resources_b.aclose()

    waiting = await _run_status(run_id)
    assert waiting.status == AgentRunStatus.WAITING_APPROVAL
    async with TestSessionLocal() as db:
        approvals = list(
            (await db.scalars(select(Approval).where(Approval.run_id == run_id))).all()
        )
    assert len(approvals) == 1
    assert approvals[0].status == ApprovalStatus.PENDING
    assert await _tickets(test_user["tenant_id"]) == []


# ---------------------------------------------------------------------------
# 5.7 终态与异常边界
# ---------------------------------------------------------------------------


async def test_terminal_runs_are_not_recovered(client, test_token):
    """completed / cancelled 的 Run 不会被超时扫描改写，也不会创建恢复任务。"""

    completed_id = await _submit(client, test_token, "已完成")
    completed_run = await _claim()
    async with TestSessionLocal.begin() as db:
        assert await agent_run_service.complete_run(
            db,
            completed_run,
            result="完成",
            ticket_id=None,
            execution_token=completed_run.execution_token,
        )
    cancelled_id = await _submit(client, test_token, "已取消")
    await _claim()
    response = await client.post(
        f"{RUNS_URL}/{cancelled_id}/cancel", headers=_auth(test_token)
    )
    assert response.status_code == 200, response.text

    async with TestSessionLocal.begin() as db:
        await db.execute(
            update(AgentRun)
            .where(AgentRun.id.in_([completed_id, cancelled_id]))
            .values(deadline_at=func.clock_timestamp() - timedelta(seconds=1))
        )
        await agent_run_service.expire_runs(db)

    assert (await _run_status(completed_id)).status == AgentRunStatus.COMPLETED
    assert (await _run_status(cancelled_id)).status == AgentRunStatus.CANCELLED
    assert await _crash_tasks(completed_id) == []
    assert await _crash_tasks(cancelled_id) == []


async def test_missing_checkpoint_fails_explicitly(client, test_token):
    """没有任何 Checkpoint 时不创建新线程，Run 明确失败。"""

    run_id = await _submit(client, test_token)
    await _claim()
    await _expire(run_id)
    task = await _claim_recovery(LEASE_A)

    resources = await _new_checkpointer()
    try:
        graph = build_ticket_agent_graph(_model_with([]), checkpointer=resources.saver)
        await agent_runs.recover_task(graph, task, 30)
    finally:
        await resources.aclose()

    failed = await _run_status(run_id)
    assert failed.status == AgentRunStatus.FAILED
    assert failed.error == agent_run_service.CHECKPOINT_MISSING_ERROR
    stored = await _task_status(task.id)
    assert stored.status == RecoveryTaskStatus.FAILED
    assert stored.last_error == agent_run_service.CHECKPOINT_MISSING_ERROR


async def test_checkpoint_read_failure_fails_explicitly(client, test_token):
    """Checkpoint 读取异常不能静默重跑，直接终止任务与 Run。"""

    run_id = await _submit(client, test_token)
    await _claim()
    await _expire(run_id)
    task = await _claim_recovery(LEASE_A)

    await agent_runs.recover_task(FailingGraph(), task, 30)

    failed = await _run_status(run_id)
    assert failed.status == AgentRunStatus.FAILED
    assert failed.error == agent_run_service.CHECKPOINT_UNREADABLE_ERROR
    stored = await _task_status(task.id)
    assert stored.status == RecoveryTaskStatus.FAILED


async def test_recovery_task_attempt_mismatch_fails_explicitly(client, test_token):
    """恢复任务与 Run 的 attempt 不一致时，明确失败而不是留下永久 recovering。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    await _write_after_tools_checkpoint(run, "tc-attempt-mismatch")
    await _expire(run_id)
    async with TestSessionLocal.begin() as db:
        task = await db.scalar(
            select(RecoveryTask).where(RecoveryTask.run_id == run_id)
        )
        task.attempt = run.attempt + 1

    task = await _claim_recovery(LEASE_A)
    resources = await _new_checkpointer()
    try:
        graph = build_ticket_agent_graph(_model_with([]), checkpointer=resources.saver)
        await agent_runs.recover_task(graph, task, 30)
    finally:
        await resources.aclose()

    failed = await _run_status(run_id)
    assert failed.status == AgentRunStatus.FAILED
    assert failed.error == "恢复任务与 Run 的 attempt 不一致。"
    assert (await _task_status(task.id)).status == RecoveryTaskStatus.FAILED


async def test_stale_worker_cannot_write_after_takeover(client, test_token, test_user):
    """超时扫描递增令牌后，旧 Worker 的 Run 写回和工具副作用都必须被拒绝。"""

    run_id = await _submit(client, test_token)
    old_run = await _claim()
    await _expire(run_id)

    async with TestSessionLocal() as db:
        assert not await agent_run_service.complete_run(
            db,
            old_run,
            result="旧结果",
            ticket_id=None,
            execution_token=old_run.execution_token,
        )
        await db.rollback()

    async with TestSessionLocal() as db:
        with pytest.raises(StaleExecutionLease):
            await tool_execution_service.execute_once(
                db,
                tenant_id=test_user["tenant_id"],
                run_id=run_id,
                attempt=old_run.attempt,
                tool_call_id="tc-stale-worker",
                tool_name="create_ticket_tool",
                arguments={},
                action=lambda db, args, commit: None,
                execution_fence=(run_id, old_run.attempt, old_run.execution_token),
            )
        await db.rollback()

    assert (await _run_status(run_id)).status == AgentRunStatus.RECOVERING
    assert await _tickets(test_user["tenant_id"]) == []


async def test_crash_recovery_respects_max_attempts(
    client, test_token, monkeypatch
):
    """持续失败的崩溃恢复达到上限后终止任务并把 Run 标记为失败。"""

    monkeypatch.setattr(settings, "AGENT_RECOVERY_MAX_ATTEMPTS", 2)
    run_id = await _submit(client, test_token)
    run = await _claim()
    await _write_after_tools_checkpoint(run, "tc-retry-seed")

    await _expire(run_id)
    failing_resources = await _new_checkpointer()
    failing = build_ticket_agent_graph(
        _model_with([RuntimeError("model down")]),
        checkpointer=failing_resources.saver,
    )
    try:
        for _ in range(2):
            task = await _claim_recovery(LEASE_A)
            await agent_runs.recover_task(failing, task, 30)
            async with TestSessionLocal() as db:
                current = await db.get(RecoveryTask, task.id)
                if current.status == RecoveryTaskStatus.PENDING:
                    current.available_at = await db.scalar(
                        select(func.clock_timestamp() - timedelta(seconds=1))
                    )
                    await db.commit()
    finally:
        await failing_resources.aclose()

    stored = await _task_status(task.id)
    assert stored.status == RecoveryTaskStatus.FAILED
    failed = await _run_status(run_id)
    assert failed.status == AgentRunStatus.FAILED
    assert "模型服务暂时不可用" in (failed.error or "")


async def test_duplicate_crash_tasks_are_not_created(client, test_token):
    """同一个 Run、同一次 attempt 重复创建恢复任务只会保留一条。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    await _expire(run_id)

    async with TestSessionLocal.begin() as db:
        existing = await db.scalar(
            select(RecoveryTask).where(RecoveryTask.run_id == run_id)
        )
        duplicate = await recovery_task_service.enqueue_run_recovery_task(
            db,
            tenant_id=run.tenant_id,
            run_id=run_id,
            attempt=run.attempt,
        )
        assert duplicate is not None and duplicate.id == existing.id

    tasks = await _crash_tasks(run_id)
    assert len(tasks) == 1
    assert tasks[0].attempt == 1
