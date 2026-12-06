"""RecoveryTask 并发认领、租约、fencing token 与崩溃恢复测试。"""

import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import func, select

from app.agents.ticket_agent.application import run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.core.config import settings
from app.models import AgentRun, Approval, RecoveryTask, Ticket
from app.models.agent_run import AgentRunStatus
from app.models.approval import ApprovalDecision, ApprovalStatus
from app.models.recovery_task import RecoveryTaskStatus
from app.services import (
    agent_run_service,
    approval_service,
    recovery_task_service,
    tool_execution_service,
)
from app.services.tool_execution_service import StaleRecoveryLease
from app.workers import agent_runs

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"
LEASE_A = "worker-a"
LEASE_B = "worker-b"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _create_ticket_call(tool_call_id="tc-recovery"):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "id": tool_call_id,
                "name": "create_ticket_tool",
                "args": {"title": "恢复任务工单", "description": "合成输入"},
            }
        ],
    )


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)


async def _setup_task(
    *, requester, run_status: str = AgentRunStatus.WAITING_APPROVAL
) -> tuple[UUID, UUID, UUID]:
    """构造 Run（WAITING_APPROVAL）+ 已批准审批 + PENDING 恢复任务。"""

    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=requester["tenant_id"],
            user_id=requester["id"],
            message="创建工单",
            status=AgentRunStatus.RUNNING,
            attempt=1,
        )
        db.add(run)
        await db.flush()
        approval = Approval(
            tenant_id=requester["tenant_id"],
            run_id=run.id,
            attempt=1,
            tool_call_id="tc-recovery",
            tool_name="create_ticket_tool",
            status=ApprovalStatus.APPROVED,
            title="审批",
            payload_snapshot={
                "tool_name": "create_ticket_tool",
                "arguments": {"title": "恢复任务工单", "description": "合成输入"},
            },
            requested_by=requester["id"],
            decided_by=requester["id"],
            decision=ApprovalDecision.APPROVED,
            decided_at=await db.scalar(select(func.clock_timestamp())),
            expires_at=await db.scalar(
                select(func.clock_timestamp() + timedelta(hours=1))
            ),
        )
        db.add(approval)
        await db.flush()
        task = await recovery_task_service.enqueue_recovery_task(
            db,
            tenant_id=requester["tenant_id"],
            run_id=run.id,
            approval_id=approval.id,
            attempt=1,
        )
        run.status = run_status
        await db.commit()
        return run.id, approval.id, task.id


async def test_concurrent_claim_only_one_worker_wins(test_user):
    _, _, task_id = await _setup_task(requester=test_user)

    async def claim(owner):
        async with TestSessionLocal.begin() as db:
            task = await recovery_task_service.claim_next_task(
                db, lease_owner=owner, lease_seconds=30
            )
            return task.id if task is not None else None

    first, second = await asyncio.gather(claim(LEASE_A), claim(LEASE_B))
    assert sorted(filter(None, [first, second])) == [task_id]
    assert first != second

    async with TestSessionLocal() as db:
        task = await db.get(RecoveryTask, task_id)
        assert task.status == RecoveryTaskStatus.RUNNING
        assert task.fencing_token == 1
        assert task.attempts == 1
        assert task.lease_owner in {LEASE_A, LEASE_B}


async def test_expired_lease_is_reclaimed_with_new_fencing_token(test_user):
    _, _, task_id = await _setup_task(requester=test_user)

    async with TestSessionLocal.begin() as db:
        task = await recovery_task_service.claim_next_task(
            db, lease_owner=LEASE_A, lease_seconds=30
        )
        assert task is not None and task.fencing_token == 1

    # 模拟租约过期。
    async with TestSessionLocal() as db:
        task = await db.get(RecoveryTask, task_id)
        task.lease_expires_at = await db.scalar(
            select(func.clock_timestamp() - timedelta(seconds=1))
        )
        await db.commit()

    async with TestSessionLocal.begin() as db:
        reclaimed = await recovery_task_service.claim_next_task(
            db, lease_owner=LEASE_B, lease_seconds=30
        )
        assert reclaimed is not None and reclaimed.id == task_id
        new_token = reclaimed.fencing_token
        assert new_token == 2
        assert reclaimed.lease_owner == LEASE_B
        assert reclaimed.attempts == 2

    # 旧 Worker 的 token 已失效：既不能完成任务，也不能写业务副作用。
    async with TestSessionLocal() as db:
        task = await db.get(RecoveryTask, task_id)
        run_id = task.run_id
        assert not await recovery_task_service.complete_task(
            db, task, fencing_token=1, lease_owner=LEASE_A
        )
        await db.rollback()

    async with TestSessionLocal() as db:
        with pytest.raises(StaleRecoveryLease):
            await tool_execution_service.execute_once(
                db,
                tenant_id=test_user["tenant_id"],
                run_id=run_id,
                attempt=1,
                tool_call_id="tc-stale",
                tool_name="create_ticket_tool",
                arguments={},
                action=lambda db, args, commit: None,
                fence=(task_id, 1, LEASE_A),
            )
        await db.rollback()


async def _pause_and_approve(client, token, requester, approver, checkpointer):
    response = await client.post(
        RUNS_URL, json={"message": "创建工单"}, headers=_auth(token)
    )
    run_id = UUID(response.json()["run_id"])
    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 30)
    graph = build_ticket_agent_graph(
        FakeChatModel([_create_ticket_call()]), checkpointer=checkpointer
    )
    await agent_runs.execute_run(graph, run, 30)

    async with TestSessionLocal() as db:
        approval = await db.scalar(select(Approval).where(Approval.run_id == run_id))
        approval_id = approval.id
    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=requester["tenant_id"],
            approver_id=approver["id"],
            approval_id=approval_id,
        )
    async with TestSessionLocal.begin() as db:
        task = await recovery_task_service.claim_next_task(
            db, lease_owner="recovery-worker", lease_seconds=60
        )
    return run_id, run, graph, task


async def test_recovery_task_duplicate_execution_is_idempotent(
    client, test_token, test_user, test_agent, postgres_checkpointer, monkeypatch
):
    monkeypatch.setattr(agent_runs, "LEASE_OWNER", "recovery-worker")
    run_id, run, graph, task = await _pause_and_approve(
        client, test_token, test_user, test_agent, postgres_checkpointer
    )
    # 用重启后的模型实例继续执行，第一次恢复完成 Run。
    restarted = build_ticket_agent_graph(
        FakeChatModel([AIMessage(content="恢复完成")]),
        checkpointer=postgres_checkpointer,
    )
    await agent_runs.recover_task(restarted, task, 30)

    # 同一任务被重复处理：Run 已是终态，不再产生副作用。
    await agent_runs.recover_task(graph, task, 30)

    async with TestSessionLocal() as db:
        tickets = (
            await db.scalars(
                select(Ticket).where(Ticket.tenant_id == test_agent["tenant_id"])
            )
        ).all()
        refreshed = await db.get(AgentRun, run_id)
        refreshed_task = await db.get(RecoveryTask, task.id)
    assert len(tickets) == 1
    assert refreshed.status == AgentRunStatus.COMPLETED
    assert refreshed_task.status == RecoveryTaskStatus.COMPLETED


async def test_worker_crash_after_checkpoint_completion_is_finalized(
    client, test_token, test_user, test_agent, postgres_checkpointer, monkeypatch
):
    """Graph 已经跑完但 Run 没写回：恢复任务应从 Checkpoint 收尾，不重放工具。"""

    monkeypatch.setattr(agent_runs, "LEASE_OWNER", "recovery-worker")
    run_id, run, graph, task = await _pause_and_approve(
        client, test_token, test_user, test_agent, postgres_checkpointer
    )

    # 模拟 Worker 在 Graph 完成后、写回 Run 前崩溃：直接跑完 Graph，Run 仍等待审批。
    context = TicketAgentContext(
        tenant_id=run.tenant_id,
        user_id=run.user_id,
        run_id=run.id,
        attempt=run.attempt,
        session_factory=TestSessionLocal,
    )
    state = await run_ticket_agent(
        build_ticket_agent_graph(
            FakeChatModel([AIMessage(content="恢复完成")]),
            checkpointer=postgres_checkpointer,
        ),
        run.message,
        context,
        run_id=run.id,
        attempt=run.attempt,
        event_session_factory=TestSessionLocal,
        thread_id=agent_run_service.langgraph_thread_id(run),
        resume={"approval_id": str(task.approval_id), "decision": "approved"},
    )
    assert state["task_status"] == "completed"
    async with TestSessionLocal() as db:
        assert (await db.get(AgentRun, run_id)).status == (
            AgentRunStatus.WAITING_APPROVAL
        )

    await agent_runs.recover_task(graph, task, 30)

    async with TestSessionLocal() as db:
        tickets = (
            await db.scalars(
                select(Ticket).where(Ticket.tenant_id == test_agent["tenant_id"])
            )
        ).all()
        refreshed = await db.get(AgentRun, run_id)
    assert len(tickets) == 1
    assert refreshed.status == AgentRunStatus.COMPLETED


async def test_recovery_retries_then_fails_run(
    client, test_token, test_user, test_agent, postgres_checkpointer, monkeypatch
):
    monkeypatch.setattr(agent_runs, "LEASE_OWNER", "recovery-worker")
    monkeypatch.setattr(settings, "AGENT_RECOVERY_MAX_ATTEMPTS", 2)
    run_id, run, graph, task = await _pause_and_approve(
        client, test_token, test_user, test_agent, postgres_checkpointer
    )
    failing = build_ticket_agent_graph(
        FakeChatModel([RuntimeError("model down")]),
        checkpointer=postgres_checkpointer,
    )
    await agent_runs.recover_task(failing, task, 30)

    async with TestSessionLocal() as db:
        refreshed_task = await db.get(RecoveryTask, task.id)
        assert refreshed_task.status == RecoveryTaskStatus.PENDING
        assert refreshed_task.attempts == 1
        assert refreshed_task.last_error
        # 跳过退避时间，模拟 Worker 到达下一次可认领时刻。
        refreshed_task.available_at = await db.scalar(
            select(func.clock_timestamp() - timedelta(seconds=1))
        )
        await db.commit()

    async with TestSessionLocal.begin() as db:
        second = await recovery_task_service.claim_next_task(
            db, lease_owner="recovery-worker", lease_seconds=60
        )
    assert second is not None
    await agent_runs.recover_task(failing, second, 30)

    async with TestSessionLocal() as db:
        refreshed_task = await db.get(RecoveryTask, task.id)
        refreshed = await db.get(AgentRun, run_id)
    assert refreshed_task.status == RecoveryTaskStatus.FAILED
    assert refreshed.status == AgentRunStatus.FAILED


async def test_cancel_run_cancels_pending_recovery_task(client, test_token, test_user):
    _, _, task_id = await _setup_task(requester=test_user)
    run_id = await _task_run_id(task_id)

    response = await client.post(
        f"{RUNS_URL}/{run_id}/cancel", headers=_auth(test_token)
    )
    assert response.status_code == 200, response.text

    async with TestSessionLocal() as db:
        task = await db.get(RecoveryTask, task_id)
    assert task.status == RecoveryTaskStatus.CANCELLED

    async with TestSessionLocal.begin() as db:
        claimed = await recovery_task_service.claim_next_task(
            db, lease_owner="any-worker", lease_seconds=30
        )
    assert claimed is None


async def _task_run_id(task_id):
    async with TestSessionLocal() as db:
        return (await db.get(RecoveryTask, task_id)).run_id


async def test_cancel_run_concurrent_with_recovery_stays_consistent(
    client, test_token, test_user, test_agent, postgres_checkpointer, monkeypatch
):
    """取消与恢复并发：Run/任务最终一致，不残留 RUNNING 任务。"""

    monkeypatch.setattr(agent_runs, "LEASE_OWNER", "recovery-worker")
    run_id, run, graph, task = await _pause_and_approve(
        client, test_token, test_user, test_agent, postgres_checkpointer
    )
    restarted = build_ticket_agent_graph(
        FakeChatModel([AIMessage(content="恢复完成")]),
        checkpointer=postgres_checkpointer,
    )

    async def cancel():
        return await client.post(
            f"{RUNS_URL}/{run_id}/cancel", headers=_auth(test_token)
        )

    response, _ = await asyncio.gather(
        cancel(), agent_runs.recover_task(restarted, task, 30)
    )
    assert response.status_code in (200, 409)

    async with TestSessionLocal() as db:
        refreshed = await db.get(AgentRun, run_id)
        refreshed_task = await db.get(RecoveryTask, task.id)
        tickets = (
            await db.scalars(
                select(Ticket).where(Ticket.tenant_id == test_user["tenant_id"])
            )
        ).all()

    assert refreshed.status in (AgentRunStatus.CANCELLED, AgentRunStatus.COMPLETED)
    assert refreshed_task.status in (
        RecoveryTaskStatus.COMPLETED,
        RecoveryTaskStatus.CANCELLED,
    )
    # 副作用最多一次；取消与已提交的工具事务并发时允许先发生一次真实写入。
    assert len(tickets) <= 1
    if refreshed.status == AgentRunStatus.COMPLETED:
        assert len(tickets) == 1


async def test_expire_and_approve_concurrently_keep_consistent_state(
    test_user, test_agent
):
    run_id, approval_id, _ = await _setup_task(requester=test_user)
    # 把审批改回 PENDING 并设置成已过期，同时 Run 仍在等待。
    async with TestSessionLocal() as db:
        approval = await db.get(Approval, approval_id)
        approval.status = ApprovalStatus.PENDING
        approval.decision = None
        approval.decided_by = None
        approval.decided_at = None
        approval.expires_at = await db.scalar(
            select(func.clock_timestamp() - timedelta(seconds=1))
        )
        await db.execute(
            RecoveryTask.__table__.delete().where(RecoveryTask.approval_id == approval_id)
        )
        await db.commit()

    async def expire():
        async with TestSessionLocal.begin() as db:
            return await approval_service.expire_approvals(db)

    async def approve():
        async with TestSessionLocal() as db:
            try:
                await approval_service.approve(
                    db,
                    tenant_id=test_user["tenant_id"],
                    approver_id=test_agent["id"],
                    approval_id=approval_id,
                )
                return "approved"
            except approval_service.ApprovalConflict:
                return "conflict"

    await asyncio.gather(expire(), approve())

    async with TestSessionLocal() as db:
        approval = await db.get(Approval, approval_id)
        run = await db.get(AgentRun, run_id)
        tasks = (
            await db.scalars(
                select(RecoveryTask).where(RecoveryTask.approval_id == approval_id)
            )
        ).all()
    assert approval.status in (ApprovalStatus.EXPIRED, ApprovalStatus.APPROVED)
    if approval.status == ApprovalStatus.EXPIRED:
        assert run.status == AgentRunStatus.FAILED
    else:
        assert run.status == AgentRunStatus.WAITING_APPROVAL
        assert len(tasks) == 1
