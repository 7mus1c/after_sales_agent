"""8.23 多租户资源隔离与 RBAC 验收矩阵。

覆盖资源：工单、Run、Run Event（含 SSE）、Approval、RAG 文档。

每个资源验证：
1. 租户内正常授权访问；
2. 跨租户读取被拒绝；
3. 跨租户写入被拒绝；
4. 客户端伪造 tenant_id / user_id / actor_id 不改变服务端身份；
5. 不泄漏资源是否存在（存在与随机 ID 返回同样的 404）。

已有测试覆盖的部分直接复用，不重复实现：
- Run / SSE 身份与所有权：tests/test_agent_run_sse.py
- RAG 文档跨租户详情与下载：tests/test_chapter13_knowledge_api.py
"""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from langchain_core.messages import AIMessage
from sqlalchemy import delete, select

from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.core.security import create_access_token
from app.models.agent_run import AgentRun
from app.models.approval import Approval, ApprovalStatus
from app.models.audit_log import AuditLog
from app.models.knowledge import Document
from app.models.permission import Permission
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.tenant import Tenant
from app.models.ticket import Ticket
from app.models.user import User
from app.models.user_role import UserRole
from app.services import (
    agent_run_service,
    approval_service,
    run_event_stream_service as stream_service,
)
from app.workers import agent_runs

from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.auth import TICKET_PERMISSIONS, get_or_create_permission
from tests.fixtures.database import TestSessionLocal

TICKETS_URL = "/api/v1/tickets"
RUNS_URL = "/api/v1/agent/runs"
APPROVALS_URL = "/api/v1/agent/approvals"
KNOWLEDGE_URL = "/api/v1/knowledge/documents"


def _auth(token, **extra):
    return {"Authorization": f"Bearer {token}", **extra}


def _token_for(identity):
    return create_access_token(str(identity["id"]), str(identity["tenant_id"]))


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(stream_service, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)
    monkeypatch.setattr(stream_service, "POLL_INTERVAL", 0.02)


async def _create_tenant_user(prefix: str, permission_codes: list[str]) -> dict:
    """创建一个独立租户与拥有指定权限的用户。"""

    async with TestSessionLocal() as db:
        tenant = Tenant(name=f"{prefix}租户", code=f"{prefix}-{uuid4().hex[:10]}")
        db.add(tenant)
        await db.flush()

        role = Role(tenant_id=tenant.id, name="测试角色", code="agent")
        db.add(role)
        await db.flush()

        catalog = {code: name for name, code in TICKET_PERMISSIONS}
        for code in permission_codes:
            permission = await get_or_create_permission(
                db, catalog.get(code, code), code
            )
            db.add(RolePermission(role_id=role.id, permission_id=permission.id))

        user = User(
            tenant_id=tenant.id,
            username=f"{prefix}_{uuid4().hex[:8]}",
            email=f"{uuid4().hex[:8]}@example.com",
            password="unused-in-tests",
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
            "role_id": role.id,
        }


async def _cleanup_tenant(tenant_id: UUID) -> None:
    async with TestSessionLocal() as db:
        # 审计记录引用用户（actor）与租户，必须先删。
        await db.execute(delete(AuditLog).where(AuditLog.tenant_id == tenant_id))
        await db.execute(delete(Ticket).where(Ticket.tenant_id == tenant_id))
        await db.execute(delete(Document).where(Document.tenant_id == tenant_id))
        await db.execute(
            delete(RolePermission).where(
                RolePermission.role_id.in_(
                    select(Role.id).where(Role.tenant_id == tenant_id)
                )
            )
        )
        await db.execute(delete(UserRole).where(UserRole.tenant_id == tenant_id))
        await db.execute(delete(User).where(User.tenant_id == tenant_id))
        await db.execute(delete(Role).where(Role.tenant_id == tenant_id))
        await db.execute(delete(Tenant).where(Tenant.id == tenant_id))
        await db.commit()


@pytest_asyncio.fixture(loop_scope="function")
async def other_tenant():
    """租户 B：拥有全部业务权限，隔离失败不能被权限不足掩盖。"""

    permissions = [code for _, code in TICKET_PERMISSIONS]
    tenant = await _create_tenant_user("other", permissions)
    yield tenant
    await _cleanup_tenant(tenant["tenant_id"])


@pytest_asyncio.fixture(loop_scope="function")
async def restricted_agent(test_tenant):
    """同租户内只有客服基础权限、没有审批权限的“普通客服”。"""

    permissions = [
        "ticket:read",
        "ticket:create",
        "ticket:update",
        "ticket:delete",
        "order:read",
        "refund:read",
        "refund:create",
        "knowledge:read",
        "agent:trace",
    ]

    async with TestSessionLocal() as db:
        role = Role(
            tenant_id=test_tenant["id"],
            name="普通客服",
            code=f"agent-{uuid4().hex[:8]}",
        )
        db.add(role)
        await db.flush()

        catalog = {code: name for name, code in TICKET_PERMISSIONS}
        for code in permissions:
            permission = await get_or_create_permission(
                db, catalog.get(code, code), code
            )
            db.add(RolePermission(role_id=role.id, permission_id=permission.id))

        user = User(
            tenant_id=test_tenant["id"],
            username=f"restricted_{uuid4().hex[:8]}",
            email=f"{uuid4().hex[:8]}@example.com",
            password="unused-in-tests",
            is_active=True,
        )
        db.add(user)
        await db.flush()
        db.add(
            UserRole(
                tenant_id=test_tenant["id"], user_id=user.id, role_id=role.id
            )
        )
        await db.commit()
        identity = {
            "id": user.id,
            "tenant_id": test_tenant["id"],
            "role_id": role.id,
        }

    yield identity

    async with TestSessionLocal() as db:
        await db.execute(
            delete(RolePermission).where(
                RolePermission.role_id == identity["role_id"]
            )
        )
        await db.execute(delete(UserRole).where(UserRole.user_id == identity["id"]))
        await db.execute(delete(User).where(User.id == identity["id"]))
        await db.execute(delete(Role).where(Role.id == identity["role_id"]))
        await db.commit()


async def _create_ticket(client, token, title="租户 A 工单") -> dict:
    response = await client.post(
        TICKETS_URL,
        json={"title": title, "description": "隔离矩阵测试", "priority": "medium"},
        headers=_auth(token),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_run_with_events(client, token) -> UUID:
    response = await client.post(RUNS_URL, json={"message": "查看我的工单"}, headers=_auth(token))
    assert response.status_code == 202, response.text
    run_id = UUID(response.json()["run_id"])

    async with TestSessionLocal.begin() as db:
        run = await agent_run_service.claim_next_run(db, 30)
    assert run is not None and str(run.id) == str(run_id)
    await agent_runs.execute_run(
        build_ticket_agent_graph(FakeChatModel([AIMessage(content="已查询")])),
        run,
        30,
    )
    return run_id


# ----------------------------------------------------------------------
# 工单
# ----------------------------------------------------------------------
async def test_ticket_isolation_matrix(client, test_tenant, test_token, other_tenant):
    ticket = await _create_ticket(client, test_token)
    ticket_id = ticket["id"]
    other_token = _token_for(other_tenant)
    other_headers = _auth(other_token)

    # 1. 租户内正常访问
    own = await client.get(f"{TICKETS_URL}/{ticket_id}", headers=_auth(test_token))
    assert own.status_code == 200

    # 2. 跨租户读取：404，且与随机 ID 返回一致（不泄漏存在性）
    cross = await client.get(f"{TICKETS_URL}/{ticket_id}", headers=other_headers)
    missing = await client.get(f"{TICKETS_URL}/{uuid4()}", headers=other_headers)
    assert cross.status_code == missing.status_code == 404
    assert cross.json() == missing.json()

    # 3. 跨租户写入：更新 / 删除 / 改状态全部 404
    patch = await client.patch(
        f"{TICKETS_URL}/{ticket_id}", json={"title": "越权改名"}, headers=other_headers
    )
    delete_response = await client.delete(
        f"{TICKETS_URL}/{ticket_id}", headers=other_headers
    )
    transition = await client.patch(
        f"{TICKETS_URL}/{ticket_id}/status",
        json={"status": "in_progress"},
        headers=other_headers,
    )
    assert patch.status_code == 404
    assert delete_response.status_code == 404
    assert transition.status_code == 404

    # 4. 列表不泄漏其他租户工单
    listing = await client.get(TICKETS_URL, headers=other_headers)
    assert listing.status_code == 200
    assert listing.json()["total"] == 0

    # 5. 伪造 tenant_id / user_id 不改变服务端身份上下文
    forged = await client.post(
        TICKETS_URL,
        json={
            "title": "伪造租户写入",
            "description": "客户端伪造 tenant_id",
            "priority": "low",
            "tenant_id": str(test_tenant["id"]),
            "customer_id": str(other_tenant["id"]),
        },
        headers={**other_headers, "X-Tenant-ID": str(test_tenant["id"])},
    )
    assert forged.status_code == 201, forged.text

    a_listing = await client.get(TICKETS_URL, headers=_auth(test_token))
    assert a_listing.json()["total"] == 1
    b_listing = await client.get(TICKETS_URL, headers=other_headers)
    assert b_listing.json()["total"] == 1
    assert b_listing.json()["items"][0]["id"] == forged.json()["id"]


# ----------------------------------------------------------------------
# Run / Run Event / SSE
# ----------------------------------------------------------------------
async def test_run_and_event_isolation_matrix(
    client, test_token, test_agent, other_tenant
):
    run_id = await _create_run_with_events(client, test_token)
    other_headers = _auth(_token_for(other_tenant))

    # 1. 租户内正常访问
    own = await client.get(f"{RUNS_URL}/{run_id}", headers=_auth(test_token))
    assert own.status_code == 200
    assert own.json()["status"] == "completed"

    # 2. 跨租户读取 Run：404
    cross = await client.get(f"{RUNS_URL}/{run_id}", headers=other_headers)
    missing = await client.get(f"{RUNS_URL}/{uuid4()}", headers=other_headers)
    assert cross.status_code == missing.status_code == 404

    # 3. 跨租户操作 Run：取消 / 重试 404
    cancel = await client.post(f"{RUNS_URL}/{run_id}/cancel", headers=other_headers)
    retry = await client.post(
        f"{RUNS_URL}/{run_id}/retry", json={"attempt": 1}, headers=other_headers
    )
    assert cancel.status_code == 404
    assert retry.status_code == 404

    # 4. 列表不泄漏
    listing = await client.get(RUNS_URL, headers=other_headers)
    assert listing.status_code == 200
    assert all(item["run_id"] != str(run_id) for item in listing.json())

    # 5. Run Event 历史与 SSE 均不可跨租户读取
    events = await client.get(f"{RUNS_URL}/{run_id}/events", headers=other_headers)
    assert events.status_code == 404
    async with client.stream(
        "GET", f"{RUNS_URL}/{run_id}/events/stream", headers=other_headers
    ) as response:
        assert response.status_code == 404

    # 6. 事件在租户内可见，且全部归属该 Run
    own_events = await client.get(
        f"{RUNS_URL}/{run_id}/events", headers=_auth(test_token)
    )
    assert own_events.status_code == 200
    payload = own_events.json()
    assert len(payload) >= 3
    assert [event["seq"] for event in payload] == list(range(1, len(payload) + 1))
    assert {event["attempt"] for event in payload} <= {0, 1}
    assert 1 in {event["attempt"] for event in payload}

    event_types = {event["event_type"] for event in payload}
    assert "status_changed" in event_types
    assert "step_started" in event_types


# ----------------------------------------------------------------------
# Approval
# ----------------------------------------------------------------------
async def _pending_approval(test_user) -> tuple[UUID, UUID]:
    async with TestSessionLocal.begin() as db:
        run = AgentRun(
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
            message="审批隔离",
            thread_id=f"thread-{uuid4()}",
            status="running",
            attempt=1,
        )
        db.add(run)
        await db.flush()
        approval = await approval_service.create_pending_approval(
            db,
            tenant_id=test_user["tenant_id"],
            run_id=run.id,
            attempt=1,
            tool_call_id=f"tc-{uuid4()}",
            tool_name="create_ticket_tool",
            title="跨租户审批测试",
            description="隔离矩阵",
            payload_snapshot={"tool_name": "create_ticket_tool", "arguments": {}},
            requested_by=test_user["id"],
        )
        return run.id, approval.id


async def test_approval_isolation_and_rbac(
    client, test_user, test_token, test_agent, other_tenant, restricted_agent
):
    run_id, approval_id = await _pending_approval(test_user)
    other_headers = _auth(_token_for(other_tenant))

    try:
        # 1. 租户 B 查看：404；随机 ID 同样 404
        cross = await client.get(f"{APPROVALS_URL}/{approval_id}", headers=other_headers)
        missing = await client.get(f"{APPROVALS_URL}/{uuid4()}", headers=other_headers)
        assert cross.status_code == missing.status_code == 404

        # 2. 租户 B 列表看不到
        listing = await client.get(APPROVALS_URL, headers=other_headers)
        assert listing.status_code == 200
        assert listing.json() == []

        # 3. 租户 B 决策：404（不能区分“不存在”和“无权限”）
        approve = await client.post(
            f"{APPROVALS_URL}/{approval_id}/approve", headers=other_headers
        )
        reject = await client.post(
            f"{APPROVALS_URL}/{approval_id}/reject",
            json={"reason": "越权拒绝"},
            headers=other_headers,
        )
        assert approve.status_code == 404
        assert reject.status_code == 404

        # 4. 普通客户没有审批权限：403
        customer_approve = await client.post(
            f"{APPROVALS_URL}/{approval_id}/approve", headers=_auth(test_token)
        )
        assert customer_approve.status_code == 403

        # 5. 普通客服（同租户但无 agent:approve）不能执行主管审批：403
        restricted_approve = await client.post(
            f"{APPROVALS_URL}/{approval_id}/approve",
            headers=_auth(_token_for(restricted_agent)),
        )
        assert restricted_approve.status_code == 403

        # 6. 具备审批权限的主管可以批准；职责分离仍然生效
        supervisor = await client.post(
            f"{APPROVALS_URL}/{approval_id}/approve", headers=_auth(_token_for(test_agent))
        )
        assert supervisor.status_code == 200, supervisor.text
        assert supervisor.json()["status"] == ApprovalStatus.APPROVED
    finally:
        async with TestSessionLocal() as db:
            await db.execute(delete(Approval).where(Approval.id == approval_id))
            await db.execute(delete(AgentRun).where(AgentRun.id == run_id))
            await db.commit()


async def test_requester_cannot_approve_own_request(client, test_user, test_agent):
    """职责分离：拥有审批权限的申请人也不能批准自己的审批单。"""

    run_id, approval_id = await _pending_approval(test_user)
    try:
        # 让申请人本身拥有 agent:approve 权限，验证职责分离而非权限缺失。
        async with TestSessionLocal() as db:
            approval = await db.get(Approval, approval_id)
            approval.requested_by = test_agent["id"]
            await db.commit()

        response = await client.post(
            f"{APPROVALS_URL}/{approval_id}/approve",
            headers=_auth(_token_for(test_agent)),
        )
        assert response.status_code == 403
    finally:
        async with TestSessionLocal() as db:
            await db.execute(delete(Approval).where(Approval.id == approval_id))
            await db.execute(delete(AgentRun).where(AgentRun.id == run_id))
            await db.commit()


# ----------------------------------------------------------------------
# RAG 知识文档
# ----------------------------------------------------------------------
async def _create_document(test_user) -> UUID:
    async with TestSessionLocal() as db:
        document = Document(
            tenant_id=test_user["tenant_id"],
            title="租户 A 售后政策",
            filename="policy-a.txt",
            mime_type="text/plain",
            file_size=32,
            storage_key=f"test/{uuid4()}.txt",
            category="policy",
            status="active",
            created_by=test_user["id"],
        )
        db.add(document)
        await db.commit()
        return document.id


async def test_knowledge_isolation_matrix(client, test_user, other_tenant):
    document_id = await _create_document(test_user)
    other_headers = _auth(_token_for(other_tenant))

    try:
        # 1. 租户 B 列表不包含租户 A 文档
        listing = await client.get(KNOWLEDGE_URL, headers=other_headers)
        assert listing.status_code == 200
        assert all(item["id"] != str(document_id) for item in listing.json()["items"])

        # 2. 跨租户读取：详情 / 下载 均 404；跨租户归档（写）同样 404
        detail = await client.get(f"{KNOWLEDGE_URL}/{document_id}", headers=other_headers)
        download = await client.get(
            f"{KNOWLEDGE_URL}/{document_id}/download", headers=other_headers
        )
        archive = await client.delete(
            f"{KNOWLEDGE_URL}/{document_id}", headers=other_headers
        )
        assert detail.status_code == download.status_code == archive.status_code == 404

        # 3. 与随机 ID 的响应一致，不泄漏存在性
        missing = await client.get(f"{KNOWLEDGE_URL}/{uuid4()}", headers=other_headers)
        assert detail.json() == missing.json()
    finally:
        async with TestSessionLocal() as db:
            await db.execute(delete(Document).where(Document.id == document_id))
            await db.commit()


# ----------------------------------------------------------------------
# 伪造身份与权限提升
# ----------------------------------------------------------------------
async def test_forged_identity_headers_are_ignored(client, test_tenant, test_token, other_tenant):
    """客户端伪造租户/用户/操作者参数，不能改变服务端身份上下文。"""

    forged_headers = {
        **_auth(_token_for(other_tenant)),
        "X-Tenant-ID": str(test_tenant["id"]),
        "X-User-ID": str(test_tenant["id"]),
        "X-Actor-ID": str(test_tenant["id"]),
    }

    response = await client.post(
        TICKETS_URL,
        json={
            "title": "伪造身份测试",
            "description": "服务端必须忽略客户端身份字段",
            "priority": "low",
            "tenant_id": str(test_tenant["id"]),
            "user_id": str(test_tenant["id"]),
            "actor_id": str(test_tenant["id"]),
        },
        headers=forged_headers,
    )
    assert response.status_code == 201, response.text

    # 工单真实归属租户 B：租户 A 不可见
    a_listing = await client.get(TICKETS_URL, headers=_auth(test_token))
    assert all(item["id"] != response.json()["id"] for item in a_listing.json()["items"])


async def test_permission_catalog_has_no_duplicate_codes():
    """权限目录不应出现重复 code，避免授权矩阵出现歧义。"""

    codes = [code for _, code in TICKET_PERMISSIONS]
    assert len(codes) == len(set(codes))
    async with TestSessionLocal() as db:
        permissions = (
            await db.scalars(select(Permission).where(Permission.code.in_(codes)))
        ).all()
    assert {permission.code for permission in permissions} == set(codes)
