"""审批服务与审批 API：租户隔离、权限、职责分离、并发与状态流转。"""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.core.security import create_access_token, hash_password
from app.models import (
    AgentRun,
    Approval,
    Permission,
    RecoveryTask,
    Role,
    RolePermission,
    Tenant,
    User,
    UserRole,
)
from app.models.agent_run import AgentRunStatus
from app.models.approval import ApprovalDecision, ApprovalStatus
from app.models.recovery_task import RecoveryTaskStatus
from app.models.run_event import RunEventType
from app.services import approval_service
from app.services.run_event_service import list_run_events

from tests.fixtures.database import TestSessionLocal

APPROVALS_URL = "/api/v1/agent/approvals"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _token_for(user):
    return create_access_token(str(user["id"]), str(user["tenant_id"]))


async def _setup_run_and_approval(
    requester,
    *,
    run_status: str = AgentRunStatus.WAITING_APPROVAL,
    attempt: int = 1,
    tool_call_id: str = "tc-approval",
    expired: bool = False,
):
    """直接构造 Run + PENDING 审批，避免依赖模型执行。"""

    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=requester["tenant_id"],
            user_id=requester["id"],
            message="创建工单",
            status=AgentRunStatus.RUNNING,
            attempt=attempt,
        )
        db.add(run)
        await db.flush()

        approval = await approval_service.create_pending_approval(
            db,
            tenant_id=requester["tenant_id"],
            run_id=run.id,
            attempt=attempt,
            tool_call_id=tool_call_id,
            tool_name="create_ticket_tool",
            title="高风险工具待审批",
            description="创建工单",
            payload_snapshot={
                "tool_name": "create_ticket_tool",
                "arguments": {"title": "审批测试", "description": "合成输入"},
            },
            requested_by=requester["id"],
        )
        run.status = run_status
        if expired:
            approval.expires_at = await db.scalar(
                select(func.clock_timestamp() - timedelta(seconds=1))
            )
        await db.commit()
        return run.id, approval.id


async def _create_other_tenant_agent():
    """创建另一个租户里拥有 agent:approve 的用户，用于跨租户隔离测试。"""

    async with TestSessionLocal() as db:
        tenant = Tenant(name="另一个租户", code=f"other-{uuid4().hex[:8]}")
        db.add(tenant)
        await db.flush()
        role = Role(tenant_id=tenant.id, name="客服", code="agent")
        db.add(role)
        await db.flush()
        permission = await db.scalar(
            select(Permission).where(Permission.code == "agent:approve")
        )
        if permission is None:
            permission = Permission(name="Agent 审批", code="agent:approve")
            db.add(permission)
            await db.flush()
        db.add(RolePermission(role_id=role.id, permission_id=permission.id))
        user = User(
            tenant_id=tenant.id,
            username=f"other_{uuid4().hex[:8]}",
            email=f"{uuid4().hex[:8]}@example.com",
            password=hash_password("TestPassword123"),
            is_active=True,
        )
        db.add(user)
        await db.flush()
        db.add(UserRole(tenant_id=tenant.id, user_id=user.id, role_id=role.id))
        await db.commit()
        return {
            "id": user.id,
            "tenant_id": tenant.id,
            "tenant_code": tenant.code,
        }


async def _cleanup_other_tenant(tenant_id):
    async with TestSessionLocal() as db:
        await db.execute(
            RolePermission.__table__.delete().where(
                RolePermission.role_id.in_(
                    select(Role.id).where(Role.tenant_id == tenant_id)
                )
            )
        )
        await db.execute(
            UserRole.__table__.delete().where(UserRole.tenant_id == tenant_id)
        )
        await db.execute(User.__table__.delete().where(User.tenant_id == tenant_id))
        await db.execute(Role.__table__.delete().where(Role.tenant_id == tenant_id))
        await db.execute(Tenant.__table__.delete().where(Tenant.id == tenant_id))
        await db.commit()


async def test_create_approval_persists_snapshot_and_event(test_user):
    run_id, approval_id = await _setup_run_and_approval(test_user)

    async with TestSessionLocal() as db:
        approval = await db.get(Approval, approval_id)
        assert approval.status == ApprovalStatus.PENDING
        assert approval.payload_snapshot["arguments"]["title"] == "审批测试"
        assert approval.requested_by == test_user["id"]

        events = await list_run_events(db, run_id)
        approval_events = [
            event
            for event in events
            if event.event_type == RunEventType.APPROVAL_REQUESTED
        ]
        assert len(approval_events) == 1
        assert approval_events[0].approval_id == approval_id
        assert approval_events[0].attempt == 1


async def test_same_tool_call_does_not_create_duplicate_approval(test_user):
    run_id, approval_id = await _setup_run_and_approval(test_user)

    async with TestSessionLocal() as db:
        again = await approval_service.create_pending_approval(
            db,
            tenant_id=test_user["tenant_id"],
            run_id=run_id,
            attempt=1,
            tool_call_id="tc-approval",
            tool_name="create_ticket_tool",
            title="重复申请",
            description=None,
            payload_snapshot={"tool_name": "create_ticket_tool", "arguments": {}},
            requested_by=test_user["id"],
        )
        await db.commit()
        assert again.id == approval_id
        count = await db.scalar(
            select(func.count()).select_from(Approval).where(Approval.run_id == run_id)
        )
        assert count == 1


async def test_approval_is_tenant_isolated(client, test_user):
    _, approval_id = await _setup_run_and_approval(test_user)
    other = await _create_other_tenant_agent()

    try:
        response = await client.get(
            f"{APPROVALS_URL}/{approval_id}", headers=_auth(_token_for(other))
        )
        assert response.status_code == 404
    finally:
        await _cleanup_other_tenant(other["tenant_id"])
        async with TestSessionLocal() as db:
            await db.execute(
                Approval.__table__.delete().where(Approval.id == approval_id)
            )
            await db.commit()


async def test_list_approvals_requires_approval_permission(client, test_user):
    response = await client.get(APPROVALS_URL, headers=_auth(_token_for(test_user)))
    assert response.status_code == 403


async def test_requester_cannot_approve_own_request(client, test_agent):
    # test_agent 同时是申请人（拥有 agent:approve），仍然要被职责分离拦住。
    _, approval_id = await _setup_run_and_approval(test_agent)
    response = await client.post(
        f"{APPROVALS_URL}/{approval_id}/approve",
        headers=_auth(_token_for(test_agent)),
    )
    assert response.status_code == 403


async def test_approve_creates_recovery_task_in_same_transaction(client, test_agent):
    # 用一个只有 customer 角色的用户作为申请人，test_agent 作为审批人。
    customer = await _make_customer(test_agent["tenant_id"])
    _, approval_id = await _setup_run_and_approval(customer)

    response = await client.post(
        f"{APPROVALS_URL}/{approval_id}/approve",
        headers=_auth(_token_for(test_agent)),
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == ApprovalStatus.APPROVED
    assert payload["decided_by"] == str(test_agent["id"])

    async with TestSessionLocal() as db:
        task = await db.scalar(
            select(RecoveryTask).where(RecoveryTask.approval_id == approval_id)
        )
        assert task is not None
        assert task.status == RecoveryTaskStatus.PENDING
        assert task.attempt == 1

        events = await list_run_events(db, task.run_id)
        assert events[-1].event_type == RunEventType.APPROVAL_RESOLVED

    # 额外用户由 test_tenant fixture 在测试结束时统一清理。


async def _customer_role_id(tenant_id):
    async with TestSessionLocal() as db:
        return await db.scalar(
            select(Role.id).where(Role.tenant_id == tenant_id, Role.code == "customer")
        )


async def test_reject_creates_recovery_task_and_reason(client, test_agent):
    customer = await _make_customer(test_agent["tenant_id"])
    _, approval_id = await _setup_run_and_approval(customer)

    response = await client.post(
        f"{APPROVALS_URL}/{approval_id}/reject",
        headers=_auth(_token_for(test_agent)),
        json={"reason": "金额不合理"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == ApprovalStatus.REJECTED
    assert payload["rejection_reason"] == "金额不合理"

    async with TestSessionLocal() as db:
        task = await db.scalar(
            select(RecoveryTask).where(RecoveryTask.approval_id == approval_id)
        )
        assert task is not None and task.status == RecoveryTaskStatus.PENDING

    # 额外用户由 test_tenant fixture 在测试结束时统一清理。


async def _make_customer(tenant_id):
    from tests.fixtures.auth import create_test_user

    async with TestSessionLocal() as db:
        tenant = await db.get(Tenant, tenant_id)
        role_id = await db.scalar(
            select(Role.id).where(Role.tenant_id == tenant_id, Role.code == "customer")
        )
    return await create_test_user(
        tenant_id=tenant_id,
        tenant_code=tenant.code,
        role_id=role_id,
        username=f"customer_{uuid4().hex[:8]}",
        email=f"{uuid4().hex[:8]}@example.com",
    )


async def test_repeat_approve_is_idempotent(client, test_agent):
    customer = await _make_customer(test_agent["tenant_id"])
    _, approval_id = await _setup_run_and_approval(customer)

    first = await client.post(
        f"{APPROVALS_URL}/{approval_id}/approve",
        headers=_auth(_token_for(test_agent)),
    )
    second = await client.post(
        f"{APPROVALS_URL}/{approval_id}/approve",
        headers=_auth(_token_for(test_agent)),
    )
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["approval_id"] == second.json()["approval_id"]

    async with TestSessionLocal() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(RecoveryTask)
            .where(RecoveryTask.approval_id == approval_id)
        )
        assert count == 1

    # 额外用户由 test_tenant fixture 在测试结束时统一清理。


async def test_opposite_decision_returns_conflict(client, test_agent):
    customer = await _make_customer(test_agent["tenant_id"])
    _, approval_id = await _setup_run_and_approval(customer)

    approved = await client.post(
        f"{APPROVALS_URL}/{approval_id}/approve",
        headers=_auth(_token_for(test_agent)),
    )
    assert approved.status_code == 200
    rejected = await client.post(
        f"{APPROVALS_URL}/{approval_id}/reject",
        headers=_auth(_token_for(test_agent)),
        json={"reason": "反悔"},
    )
    assert rejected.status_code == 409

    # 额外用户由 test_tenant fixture 在测试结束时统一清理。


async def test_concurrent_approve_and_reject_only_one_wins(test_agent):
    customer = await _make_customer(test_agent["tenant_id"])
    _, approval_id = await _setup_run_and_approval(customer)

    async def decide(approve: bool):
        async with TestSessionLocal() as db:
            try:
                if approve:
                    await approval_service.approve(
                        db,
                        tenant_id=test_agent["tenant_id"],
                        approver_id=test_agent["id"],
                        approval_id=approval_id,
                    )
                else:
                    await approval_service.reject(
                        db,
                        tenant_id=test_agent["tenant_id"],
                        approver_id=test_agent["id"],
                        approval_id=approval_id,
                        reason="并发拒绝",
                    )
                return "ok"
            except approval_service.ApprovalConflict:
                return "conflict"

    results = await asyncio.gather(decide(True), decide(False))
    assert sorted(results) == ["conflict", "ok"]

    async with TestSessionLocal() as db:
        await db.execute(
            RecoveryTask.__table__.delete().where(
                RecoveryTask.approval_id == approval_id
            )
        )
        await db.commit()

    # 额外用户由 test_tenant fixture 在测试结束时统一清理。


async def test_expired_approval_fails_waiting_run(test_user):
    run_id, approval_id = await _setup_run_and_approval(test_user, expired=True)

    async with TestSessionLocal.begin() as db:
        count = await approval_service.expire_approvals(db)
    assert count >= 1

    async with TestSessionLocal() as db:
        approval = await db.get(Approval, approval_id)
        run = await db.get(AgentRun, run_id)
        assert approval.status == ApprovalStatus.EXPIRED
        assert run.status == AgentRunStatus.FAILED
        events = await list_run_events(db, run_id)
        assert any(
            event.event_type == RunEventType.APPROVAL_EXPIRED for event in events
        )


async def test_cancel_pending_approval_cancels_run(test_user):
    run_id, approval_id = await _setup_run_and_approval(test_user)

    async with TestSessionLocal() as db:
        approval = await approval_service.cancel(
            db,
            tenant_id=test_user["tenant_id"],
            actor_id=test_user["id"],
            approval_id=approval_id,
        )
        assert approval.status == ApprovalStatus.CANCELLED

    async with TestSessionLocal() as db:
        run = await db.get(AgentRun, run_id)
        assert run.status == AgentRunStatus.CANCELLED
        events = await list_run_events(db, run_id)
        assert any(
            event.event_type == RunEventType.APPROVAL_CANCELLED for event in events
        )


async def _expired_event_count(run_id) -> int:
    async with TestSessionLocal() as db:
        events = await list_run_events(db, run_id)
    return len(
        [event for event in events if event.event_type == RunEventType.APPROVAL_EXPIRED]
    )


async def _approval_state(approval_id):
    async with TestSessionLocal() as db:
        approval = await db.get(Approval, approval_id)
        tasks = await db.scalar(
            select(func.count())
            .select_from(RecoveryTask)
            .where(RecoveryTask.approval_id == approval_id)
        )
        run = await db.get(AgentRun, approval.run_id)
    return approval, tasks, run


def _assert_expired(approval, tasks, run):
    assert approval.status == ApprovalStatus.EXPIRED
    assert approval.decision == ApprovalDecision.EXPIRED
    assert approval.decided_at is not None
    assert tasks == 0
    # 等待中的 Run 不能因为审批过期而永久停留在 waiting_approval。
    assert run.status == AgentRunStatus.FAILED


async def test_expired_approval_cannot_be_approved_before_worker_scan(
    client, test_agent
):
    """已过期但 Worker 尚未扫描时，批准必须返回 409 并原子转为 EXPIRED。"""

    customer = await _make_customer(test_agent["tenant_id"])
    run_id, approval_id = await _setup_run_and_approval(customer, expired=True)

    response = await client.post(
        f"{APPROVALS_URL}/{approval_id}/approve",
        headers=_auth(_token_for(test_agent)),
    )
    assert response.status_code == 409

    approval, tasks, run = await _approval_state(approval_id)
    _assert_expired(approval, tasks, run)
    assert await _expired_event_count(run_id) == 1

    # 后台扫描随后运行，不得重复写 approval_expired。
    async with TestSessionLocal.begin() as db:
        await approval_service.expire_approvals(db)
    approval, tasks, run = await _approval_state(approval_id)
    _assert_expired(approval, tasks, run)
    assert await _expired_event_count(run_id) == 1


async def test_expired_approval_cannot_be_rejected_before_worker_scan(
    client, test_agent
):
    """已过期但 Worker 尚未扫描时，拒绝必须返回 409 并原子转为 EXPIRED。"""

    customer = await _make_customer(test_agent["tenant_id"])
    run_id, approval_id = await _setup_run_and_approval(customer, expired=True)

    response = await client.post(
        f"{APPROVALS_URL}/{approval_id}/reject",
        headers=_auth(_token_for(test_agent)),
        json={"reason": "迟到的拒绝"},
    )
    assert response.status_code == 409

    approval, tasks, run = await _approval_state(approval_id)
    _assert_expired(approval, tasks, run)
    assert approval.rejection_reason is None
    assert await _expired_event_count(run_id) == 1


async def test_expired_approve_concurrent_with_expire_scanner_writes_one_event(
    test_agent,
):
    """决策过期检查与后台过期扫描并发：状态转换原子且事件只写一次。"""

    customer = await _make_customer(test_agent["tenant_id"])
    run_id, approval_id = await _setup_run_and_approval(customer, expired=True)

    async def decide():
        async with TestSessionLocal() as db:
            try:
                await approval_service.approve(
                    db,
                    tenant_id=test_agent["tenant_id"],
                    approver_id=test_agent["id"],
                    approval_id=approval_id,
                )
                return "approved"
            except approval_service.ApprovalConflict:
                return "conflict"

    async def scan():
        async with TestSessionLocal.begin() as db:
            return await approval_service.expire_approvals(db)

    results = await asyncio.gather(decide(), scan())

    approval, tasks, run = await _approval_state(approval_id)
    assert "conflict" in results
    _assert_expired(approval, tasks, run)
    assert await _expired_event_count(run_id) == 1


async def test_approved_and_rejected_before_expiry_are_unaffected(client, test_agent):
    """未过期审批的正常批准/拒绝不受过期检查影响。"""

    customer = await _make_customer(test_agent["tenant_id"])
    _, approval_id = await _setup_run_and_approval(customer)
    response = await client.post(
        f"{APPROVALS_URL}/{approval_id}/approve",
        headers=_auth(_token_for(test_agent)),
    )
    assert response.status_code == 200
    assert response.json()["status"] == ApprovalStatus.APPROVED

    _, second_id = await _setup_run_and_approval(
        customer, tool_call_id="tc-second"
    )
    response = await client.post(
        f"{APPROVALS_URL}/{second_id}/reject",
        headers=_auth(_token_for(test_agent)),
        json={"reason": "正常拒绝"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == ApprovalStatus.REJECTED


async def test_approval_with_wrong_attempt_is_rejected(test_agent):
    customer = await _make_customer(test_agent["tenant_id"])
    run_id, approval_id = await _setup_run_and_approval(customer)

    async with TestSessionLocal() as db:
        run = await db.get(AgentRun, run_id)
        run.attempt = 2
        await db.commit()

    async with TestSessionLocal() as db:
        with pytest.raises(approval_service.ApprovalConflict):
            await approval_service.approve(
                db,
                tenant_id=test_agent["tenant_id"],
                approver_id=test_agent["id"],
                approval_id=approval_id,
            )

    # 额外用户由 test_tenant fixture 在测试结束时统一清理。
