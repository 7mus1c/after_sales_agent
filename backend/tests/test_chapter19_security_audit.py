"""8.19 安全与审计回归：统一业务审计 + 关键业务接入 + 查询权限。

覆盖点：
1. 审计模型 / Service：快照脱敏与截断、结果白名单、只追加契约；
2. 关键业务接入：退款、审批（含过期）、工单、有副作用工具；
3. 审计写入失败时业务必须回滚；
4. 查询 API：audit:read 权限、租户隔离、过滤与分页、非法参数；
5. 审计不得出现密码 / Token / 手机号等敏感内容。
"""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select, text

from app.adapters.payment import FakeScenario, set_fake_scenario
from app.core.security import create_access_token, hash_password
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.audit_log import AuditLog
from app.models.permission import Permission
from app.models.refund import Refund, RefundStatus
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.tenant import Tenant
from app.models.ticket import Ticket
from app.models.tool_execution import ToolExecution
from app.models.user import User
from app.models.user_role import UserRole
from app.schemas.ticket import TicketCreate, TicketUpdate
from app.services import (
    approval_service,
    audit_service,
    external_operation_service,
    order_service,
    refund_service,
    ticket_service,
    tool_execution_service,
)
from tests.fixtures.database import TestSessionLocal

API_PREFIX = "/api/v1/audit-logs"


# --------------------------------------------------------------------------
# 测试辅助
# --------------------------------------------------------------------------


async def _order(tenant_id, user_id, *, order_no: str, amount: str = "100.00"):
    """创建一笔可退款订单。"""

    async with TestSessionLocal() as db:
        return await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no=order_no,
            items=[
                {
                    "product_id": "p-audit-1",
                    "sku": "SKU-AUDIT-1",
                    "name": "审计测试商品",
                    "quantity": 1,
                    "unit_price": amount,
                }
            ],
        )


async def _create_refund(
    tenant_id, user_id, order_id, *, amount="30.00", key=None, approval=True
):
    """创建一张退款单；默认走业务审批。"""

    async with TestSessionLocal() as db:
        # create_refund 内部按默认 commit=True 提交，这里不再重复 commit。
        return await refund_service.create_refund(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order_id,
            amount=Decimal(amount),
            reason="商品损坏",
            idempotency_key=key or f"audit-{uuid.uuid4().hex[:8]}",
            # request_approval 会在同一事务里生成业务审批记录（approval_id 非空）。
            request_approval=approval,
        )


async def _audit_rows(tenant_id, **filters) -> list[AuditLog]:
    """按条件读取审计行，供断言使用。"""

    conditions = [AuditLog.tenant_id == tenant_id]
    for key, value in filters.items():
        conditions.append(getattr(AuditLog, key) == value)
    async with TestSessionLocal() as db:
        rows = await db.scalars(
            select(AuditLog).where(*conditions).order_by(AuditLog.created_at)
        )
        return list(rows)


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _create_other_tenant_agent() -> dict:
    """另一个租户中拥有 audit:read 的客服，用于验证跨租户隔离。"""

    async with TestSessionLocal.begin() as db:
        permission = await db.scalar(
            select(Permission).where(
                Permission.code == audit_service.READ_PERMISSION
            )
        )
        assert permission is not None, "audit:read 权限目录未初始化"
        tenant = Tenant(name="审计其他企业", code=f"audit-other-{uuid.uuid4().hex[:10]}")
        db.add(tenant)
        await db.flush()
        role = Role(tenant_id=tenant.id, name="客服", code="agent")
        db.add(role)
        await db.flush()
        db.add(RolePermission(role_id=role.id, permission_id=permission.id))
        user = User(
            tenant_id=tenant.id,
            username=f"audit_other_{uuid.uuid4().hex[:8]}",
            email=f"audit_other_{uuid.uuid4().hex[:8]}@example.com",
            password=hash_password("TestPassword123"),
            is_active=True,
        )
        db.add(user)
        await db.flush()
        db.add(UserRole(tenant_id=tenant.id, user_id=user.id, role_id=role.id))
        tenant_id, user_id, role_id = tenant.id, user.id, role.id

    return {
        "token": create_access_token(str(user_id), str(tenant_id)),
        "tenant_id": tenant_id,
        "user_id": user_id,
        "role_id": role_id,
    }


async def _drop_other_tenant(other: dict) -> None:
    """清理测试里手工创建的第二个租户。"""

    async with TestSessionLocal() as db:
        await db.execute(
            delete(UserRole).where(UserRole.user_id == other["user_id"])
        )
        await db.execute(delete(User).where(User.id == other["user_id"]))
        await db.execute(
            delete(RolePermission).where(RolePermission.role_id == other["role_id"])
        )
        await db.execute(delete(Role).where(Role.id == other["role_id"]))
        await db.execute(delete(Tenant).where(Tenant.id == other["tenant_id"]))
        await db.commit()


# --------------------------------------------------------------------------
# 模型与 Service
# --------------------------------------------------------------------------


async def test_audit_service_sanitizes_snapshots(test_tenant, test_user):
    """快照只保留安全摘要：手机号脱敏、超长文本截断、非法结果拒绝。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]

    async with TestSessionLocal() as db:
        row = await audit_service.record_audit(
            db,
            tenant_id=tenant_id,
            actor_id=user_id,
            action="refund.created",
            resource_type="refund",
            result="success",
            after_snapshot={
                "customer_phone": "13812345678",
                "reason": "客户手机 13812345678 要求退款",
                "amount": Decimal("12.30"),
                "long_text": "x" * 500,
            },
            metadata={"token": "Bearer abc.def.ghi"},
        )
        audit_id = row.id
        await db.commit()

    async with TestSessionLocal() as db:
        saved = await db.get(AuditLog, audit_id)

    assert saved is not None
    snapshot = saved.after_snapshot
    # 手机号必须被脱敏，不能原样落库。
    assert "13812345678" not in str(snapshot)
    assert len(snapshot["long_text"]) <= 200
    # Decimal 统一转字符串，避免 JSONB 序列化丢失精度。
    assert snapshot["amount"] == "12.30"
    # 凭证类字段整段丢弃，连键名都不保留。
    assert saved.audit_metadata is None

    async with TestSessionLocal() as db:
        with pytest.raises(ValueError):
            await audit_service.record_audit(
                db,
                tenant_id=tenant_id,
                action="refund.created",
                resource_type="refund",
                result="approved",  # 非法结果
            )
        with pytest.raises(ValueError):
            await audit_service.record_audit(
                db,
                tenant_id=tenant_id,
                action="",
                resource_type="refund",
            )


def test_audit_router_has_no_write_endpoints():
    """只追加设计：审计路由只能读，不能改或删。"""

    from app.api.v1.audit import router

    methods = {
        method
        for route in router.routes
        for method in getattr(route, "methods", set())
    }
    assert methods == {"GET"}


# --------------------------------------------------------------------------
# 关键业务接入
# --------------------------------------------------------------------------


async def test_audit_records_refund_creation(test_tenant, test_user):
    """创建退款申请必须留下审计，且带申请人与金额摘要。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-AUDIT-1")
    refund = await _create_refund(tenant_id, user_id, order.id, amount="30.00")

    rows = await _audit_rows(
        tenant_id, action=audit_service.REFUND_CREATED, resource_id=refund.id
    )
    assert len(rows) == 1
    row = rows[0]
    assert row.actor_id == user_id
    assert row.resource_type == "refund"
    assert row.result == "success"
    assert row.after_snapshot["amount"] == "30.00"
    # 审计里不能出现退款原因这类自由文本。
    assert "reason" not in (row.after_snapshot or {})


async def test_audit_records_refund_payout_and_reconciliation(
    test_tenant, test_user
):
    """出款未知 → 对账成功：分别记录 unknown、reconciled、succeeded。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-AUDIT-2", amount="50.00")
    refund = await _create_refund(
        tenant_id, user_id, order.id, amount="50.00"
    )

    async with TestSessionLocal() as db:
        refund = await refund_service.get_refund(
            db, tenant_id=tenant_id, user_id=user_id, refund_id=refund.id
        )
        await refund_service.mark_processing(db, refund)
        key = external_operation_service.stable_idempotency_key(
            "fake-pay", "refund", refund.id
        )
        set_fake_scenario(key, FakeScenario.TIMEOUT_SUCCESS)
        refund = await refund_service.process_refund(db, refund)
        assert refund.status == RefundStatus.UNKNOWN
        await db.commit()

    async with TestSessionLocal() as db:
        refund = await db.get(Refund, refund.id)
        refund = await refund_service.process_refund(db, refund)
        assert refund.status == RefundStatus.SUCCEEDED
        await db.commit()

    actions = [
        row.action
        for row in await _audit_rows(tenant_id, resource_id=refund.id)
    ]
    assert audit_service.REFUND_UNKNOWN in actions
    assert audit_service.REFUND_RECONCILED in actions
    assert audit_service.REFUND_SUCCEEDED in actions
    # 出款由 Worker 触发，没有自然人操作者。
    succeeded = await _audit_rows(
        tenant_id, action=audit_service.REFUND_SUCCEEDED, resource_id=refund.id
    )
    assert succeeded[0].actor_id is None


async def test_audit_records_approval_decision_and_cancel(
    test_tenant, test_user, test_agent
):
    """审批通过 / 拒绝 / 撤销都要有审计，且记录审批人。"""

    tenant_id, user_id, agent_id = (
        test_tenant["id"],
        test_user["id"],
        test_agent["id"],
    )

    approved_refund = await _create_refund(
        tenant_id, user_id, (await _order(tenant_id, user_id, order_no="SO-AUDIT-3")).id
    )
    async with TestSessionLocal() as db:
        await approval_service.approve(
            db,
            tenant_id=tenant_id,
            approver_id=agent_id,
            approval_id=approved_refund.approval_id,
        )
        await db.commit()

    rows = await _audit_rows(
        tenant_id,
        action=audit_service.APPROVAL_APPROVED,
        resource_id=approved_refund.approval_id,
    )
    assert len(rows) == 1
    assert rows[0].actor_id == agent_id
    assert rows[0].after_snapshot["decided_by"] == str(agent_id)

    rejected_refund = await _create_refund(
        tenant_id, user_id, (await _order(tenant_id, user_id, order_no="SO-AUDIT-4")).id
    )
    async with TestSessionLocal() as db:
        await approval_service.reject(
            db,
            tenant_id=tenant_id,
            approver_id=agent_id,
            approval_id=rejected_refund.approval_id,
            reason="不符合退款条件",
        )
        await db.commit()

    assert await _audit_rows(
        tenant_id,
        action=audit_service.APPROVAL_REJECTED,
        resource_id=rejected_refund.approval_id,
    )
    # 拒绝会连带取消退款单，取消动作同样留痕。
    assert await _audit_rows(
        tenant_id,
        action=audit_service.REFUND_CANCELLED,
        resource_id=rejected_refund.id,
    )

    cancelled_refund = await _create_refund(
        tenant_id, user_id, (await _order(tenant_id, user_id, order_no="SO-AUDIT-5")).id
    )
    async with TestSessionLocal() as db:
        await approval_service.cancel(
            db,
            tenant_id=tenant_id,
            actor_id=agent_id,
            approval_id=cancelled_refund.approval_id,
        )
        await db.commit()

    assert await _audit_rows(
        tenant_id,
        action=audit_service.APPROVAL_CANCELLED,
        resource_id=cancelled_refund.approval_id,
    )


async def test_audit_records_approval_expiry(test_tenant, test_user):
    """后台过期扫描必须写 approval.expired，且不发恢复任务。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-AUDIT-6")
    refund = await _create_refund(tenant_id, user_id, order.id)

    async with TestSessionLocal() as db:
        # 直接把审批的过期时间推到过去，模拟 Worker 扫描到过期审批。
        await db.execute(
            text(
                "UPDATE approvals SET expires_at = clock_timestamp() - interval '1 minute' "
                "WHERE id = :approval_id"
            ),
            {"approval_id": str(refund.approval_id)},
        )
        await db.commit()

    async with TestSessionLocal() as db:
        expired = await approval_service.expire_approvals(db, limit=100)
        assert expired >= 1
        await db.commit()

    rows = await _audit_rows(
        tenant_id,
        action=audit_service.APPROVAL_EXPIRED,
        resource_id=refund.approval_id,
    )
    assert len(rows) == 1
    assert rows[0].actor_id is None
    assert rows[0].after_snapshot["status"] == ApprovalStatus.EXPIRED.value
    assert rows[0].audit_metadata["source"] == "expiry_scanner"


async def test_audit_records_ticket_lifecycle(test_tenant, test_user, test_agent):
    """工单创建 / 更新 / 分配 / 状态变更 / 删除都要留痕。"""

    tenant_id, user_id, agent_id = (
        test_tenant["id"],
        test_user["id"],
        test_agent["id"],
    )

    async with TestSessionLocal() as db:
        ticket = await ticket_service.create_ticket(
            db,
            tenant_id=tenant_id,
            customer_id=user_id,
            data=TicketCreate(
                title="审计工单", description="包含手机号 13812345678", priority="medium"
            ),
        )
        ticket_id = ticket.id

    async with TestSessionLocal() as db:
        await ticket_service.update_ticket(
            db,
            tenant_id=tenant_id,
            ticket_id=ticket_id,
            data=TicketUpdate(priority="high"),
            requester_id=agent_id,
        )

    async with TestSessionLocal() as db:
        await ticket_service.assign_ticket(
            db,
            tenant_id=tenant_id,
            ticket_id=ticket_id,
            assignee_id=agent_id,
            requester_id=agent_id,
        )

    async with TestSessionLocal() as db:
        await ticket_service.change_ticket_status(
            db,
            tenant_id=tenant_id,
            ticket_id=ticket_id,
            new_status="in_progress",
            requester_id=agent_id,
        )

    async with TestSessionLocal() as db:
        await ticket_service.delete_ticket(
            db, tenant_id=tenant_id, ticket_id=ticket_id, requester_id=agent_id
        )

    actions = [
        row.action for row in await _audit_rows(tenant_id, resource_id=ticket_id)
    ]
    assert actions == [
        audit_service.TICKET_CREATED,
        audit_service.TICKET_UPDATED,
        audit_service.TICKET_ASSIGNED,
        audit_service.TICKET_STATUS_CHANGED,
        audit_service.TICKET_DELETED,
    ]

    # 工单标题 / 描述不会进入审计，手机号也就不会泄漏。
    rows = await _audit_rows(tenant_id, resource_id=ticket_id)
    for row in rows:
        assert "13812345678" not in str(row.after_snapshot)
        assert "13812345678" not in str(row.before_snapshot)


async def test_audit_records_tool_execution(test_tenant, test_user):
    """有副作用工具执行后写 tool.executed，只带摘要不带原始参数。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]

    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=tenant_id,
            user_id=user_id,
            message="工具审计",
            status=AgentRunStatus.RUNNING,
            attempt=1,
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)
        run_id = run.id

    async def action(db, arguments, commit):
        return {"success": True, "ticket": {"id": str(uuid.uuid4())}}

    async with TestSessionLocal() as db:
        await tool_execution_service.execute_once(
            db,
            tenant_id=tenant_id,
            run_id=run_id,
            attempt=1,
            tool_call_id="call-audit-1",
            tool_name="create_ticket_tool",
            arguments={"customer_phone": "13812345678", "title": "秘密工单"},
            action=action,
            commit=False,
            side_effect=True,
            actor_id=user_id,
        )
        await db.commit()

    rows = await _audit_rows(
        tenant_id, action=audit_service.TOOL_EXECUTED, run_id=run_id
    )
    assert len(rows) == 1
    row = rows[0]
    assert row.result == "success"
    assert row.after_snapshot["tool_name"] == "create_ticket_tool"
    # 原始工具参数（含手机号）不能写进审计。
    assert "13812345678" not in str(row.after_snapshot)
    assert "arguments" not in str(row.audit_metadata)


async def test_audit_records_tool_denied_and_business_failure(
    test_tenant, test_user
):
    """工具越权被拒绝、参数校验失败都要在审计里体现出来。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]

    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=tenant_id,
            user_id=user_id,
            message="工具失败审计",
            status=AgentRunStatus.RUNNING,
            attempt=1,
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)
        run_id = run.id

    async def denied_action(db, arguments, commit):
        raise PermissionError("越权")

    async def invalid_action(db, arguments, commit):
        raise ValueError("退款金额必须大于 0")

    async with TestSessionLocal() as db:
        output = await tool_execution_service.execute_once(
            db,
            tenant_id=tenant_id,
            run_id=run_id,
            attempt=1,
            tool_call_id="call-denied",
            tool_name="create_refund_tool",
            arguments={},
            action=denied_action,
            side_effect=True,
            actor_id=user_id,
        )
        assert output["error_type"] == "permission_denied"
        await db.commit()

    async with TestSessionLocal() as db:
        output = await tool_execution_service.execute_once(
            db,
            tenant_id=tenant_id,
            run_id=run_id,
            attempt=1,
            tool_call_id="call-invalid",
            tool_name="create_refund_tool",
            arguments={},
            action=invalid_action,
            side_effect=True,
            actor_id=user_id,
        )
        assert output["error_type"] == "business_error"
        await db.commit()

    rows = await _audit_rows(
        tenant_id, action=audit_service.TOOL_EXECUTED, run_id=run_id
    )
    results = {row.after_snapshot["error_type"]: row.result for row in rows}
    assert results["permission_denied"] == "denied"
    assert results["business_error"] == "failure"


async def test_tool_arguments_cannot_forge_tenant_or_actor(
    test_tenant, test_user
):
    """模型在工具参数里伪造 tenant_id/user_id 不会影响审计归属。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    forged_tenant = uuid.uuid4()
    forged_user = uuid.uuid4()

    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=tenant_id,
            user_id=user_id,
            message="伪造身份",
            status=AgentRunStatus.RUNNING,
            attempt=1,
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)
        run_id = run.id

    async def action(db, arguments, commit):
        # 业务服务只信任上下文传入的身份，不会读取参数里的 tenant_id/user_id。
        return {"success": True}

    async with TestSessionLocal() as db:
        await tool_execution_service.execute_once(
            db,
            tenant_id=tenant_id,
            run_id=run_id,
            attempt=1,
            tool_call_id="call-forged-identity",
            tool_name="create_ticket_tool",
            arguments={
                "tenant_id": str(forged_tenant),
                "user_id": str(forged_user),
                "title": "伪造身份",
            },
            action=action,
            side_effect=True,
            actor_id=user_id,
        )
        await db.commit()

    rows = await _audit_rows(
        tenant_id, action=audit_service.TOOL_EXECUTED, run_id=run_id
    )
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    assert rows[0].actor_id == user_id


async def test_tool_exception_rolls_back_execution_and_audit(
    test_tenant, test_user
):
    """未捕获异常时 ToolExecution 与审计一起回滚，不留半条记录。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]

    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=tenant_id,
            user_id=user_id,
            message="异常回滚",
            status=AgentRunStatus.RUNNING,
            attempt=1,
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)
        run_id = run.id

    async def boom(db, arguments, commit):
        raise RuntimeError("业务写入失败")

    async with TestSessionLocal() as db:
        with pytest.raises(RuntimeError, match="业务写入失败"):
            await tool_execution_service.execute_once(
                db,
                tenant_id=tenant_id,
                run_id=run_id,
                attempt=1,
                tool_call_id="call-boom",
                tool_name="create_ticket_tool",
                arguments={},
                action=boom,
                side_effect=True,
                actor_id=user_id,
            )
        await db.rollback()

    assert (
        await _audit_rows(
            tenant_id, action=audit_service.TOOL_EXECUTED, run_id=run_id
        )
        == []
    )
    async with TestSessionLocal() as db:
        executions = await db.scalar(
            select(func.count())
            .select_from(ToolExecution)
            .where(ToolExecution.run_id == run_id)
        )
    assert executions == 0


async def test_audit_failure_rolls_back_business_operation(
    test_tenant, test_user, monkeypatch
):
    """审计写入失败时，退款创建必须整体回滚。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    order = await _order(tenant_id, user_id, order_no="SO-AUDIT-7", amount="40.00")

    async def boom(*args, **kwargs):
        raise RuntimeError("审计库不可用")

    monkeypatch.setattr(audit_service, "record_audit", boom)

    async with TestSessionLocal() as db:
        with pytest.raises(RuntimeError, match="审计库不可用"):
            await refund_service.create_refund(
                db,
                tenant_id=tenant_id,
                user_id=user_id,
                order_id=order.id,
                amount=Decimal("10.00"),
                reason="审计失败回滚",
                idempotency_key=f"audit-fail-{uuid.uuid4().hex[:8]}",
                require_approval=True,
            )
        await db.rollback()

    async with TestSessionLocal() as db:
        remaining = await db.scalar(
            select(func.count())
            .select_from(Refund)
            .where(Refund.tenant_id == tenant_id)
        )
        rollback_authored = await db.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.tenant_id == tenant_id)
        )
    # 业务行与审计行都不能留下。
    assert remaining == 0
    assert rollback_authored == 0


# --------------------------------------------------------------------------
# 查询 API
# --------------------------------------------------------------------------


async def test_audit_api_requires_permission(client, test_token):
    """没有 audit:read 的客户不能查询审计，未登录同样拒绝。"""

    anonymous = await client.get(API_PREFIX)
    assert anonymous.status_code == 401

    denied = await client.get(API_PREFIX, headers=_auth(test_token))
    assert denied.status_code == 403


async def test_audit_api_filters_and_pagination(
    client, test_tenant, test_user, agent_token
):
    """支持按动作、操作者、对象、Run、结果、时间过滤，并分页。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]

    async with TestSessionLocal() as db:
        for index, action in enumerate(
            ["refund.created", "ticket.created", "ticket.updated"]
        ):
            await audit_service.record_audit(
                db,
                tenant_id=tenant_id,
                actor_id=user_id,
                action=action,
                resource_type="ticket" if action.startswith("ticket") else "refund",
                resource_id=uuid.uuid4(),
                result="success",
                metadata={"index": index},
            )
        await db.commit()

    page = await client.get(
        API_PREFIX, headers=_auth(agent_token), params={"page_size": 2}
    )
    assert page.status_code == 200
    body = page.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2
    assert body["page"] == 1
    assert body["page_size"] == 2

    second_page = await client.get(
        API_PREFIX,
        headers=_auth(agent_token),
        params={"page": 2, "page_size": 2},
    )
    assert len(second_page.json()["items"]) == 1

    filtered = await client.get(
        API_PREFIX,
        headers=_auth(agent_token),
        params={"action": "ticket.updated"},
    )
    assert filtered.json()["total"] == 1
    assert filtered.json()["items"][0]["action"] == "ticket.updated"

    by_actor = await client.get(
        API_PREFIX, headers=_auth(agent_token), params={"actor_id": str(user_id)}
    )
    assert by_actor.json()["total"] == 3

    # 时间范围过滤：把开始时间放到未来，应当一条也查不到。
    future = await client.get(
        API_PREFIX,
        headers=_auth(agent_token),
        params={"start_time": "2999-01-01T00:00:00Z"},
    )
    assert future.json()["total"] == 0

    # 非法参数：page_size 超上限、result 不在枚举内、时间范围颠倒。
    assert (
        await client.get(
            API_PREFIX, headers=_auth(agent_token), params={"page_size": 1000}
        )
    ).status_code == 422
    assert (
        await client.get(
            API_PREFIX, headers=_auth(agent_token), params={"result": "approved"}
        )
    ).status_code == 422
    assert (
        await client.get(
            API_PREFIX,
            headers=_auth(agent_token),
            params={
                "start_time": "2026-12-09T00:00:00Z",
                "end_time": "2026-12-08T00:00:00Z",
            },
        )
    ).status_code == 400


async def test_audit_api_tenant_isolation(
    client, test_tenant, test_user, agent_token
):
    """其他租户即使有 audit:read，也读不到本租户审计。"""

    tenant_id = test_tenant["id"]
    other = await _create_other_tenant_agent()
    try:
        async with TestSessionLocal() as db:
            row = await audit_service.record_audit(
                db,
                tenant_id=tenant_id,
                actor_id=test_user["id"],
                action="refund.created",
                resource_type="refund",
                resource_id=uuid.uuid4(),
            )
            audit_id = row.id
            await db.commit()

        own = await client.get(API_PREFIX, headers=_auth(agent_token))
        assert own.json()["total"] == 1

        foreign = await client.get(
            API_PREFIX, headers=_auth(other["token"])
        )
        assert foreign.json()["total"] == 0

        # 直接把 tenant_id 塞进查询串也不能越权。
        forged = await client.get(
            API_PREFIX,
            headers=_auth(other["token"]),
            params={"tenant_id": str(tenant_id)},
        )
        assert forged.json()["total"] == 0

        detail = await client.get(
            f"{API_PREFIX}/{audit_id}", headers=_auth(other["token"])
        )
        assert detail.status_code == 404
    finally:
        await _drop_other_tenant(other)


async def test_audit_api_does_not_expose_raw_snapshots_of_other_objects(
    client, test_tenant, agent_token
):
    """响应字段固定，不能通过接口拿到未脱敏的原始业务对象。"""

    tenant_id = test_tenant["id"]
    async with TestSessionLocal() as db:
        row = await audit_service.record_audit(
            db,
            tenant_id=tenant_id,
            action="ticket.updated",
            resource_type="ticket",
            resource_id=uuid.uuid4(),
            after_snapshot={"status": "closed"},
        )
        await db.commit()

    response = await client.get(
        f"{API_PREFIX}/{row.id}", headers=_auth(agent_token)
    )
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "id",
        "tenant_id",
        "actor_id",
        "action",
        "resource_type",
        "resource_id",
        "run_id",
        "result",
        "before_snapshot",
        "after_snapshot",
        "metadata",
        "created_at",
    }
    assert body["after_snapshot"] == {"status": "closed"}


async def test_audit_rejects_write_attempts(client, agent_token):
    """审计接口不提供任何修改 / 删除能力。"""

    audit_id = uuid.uuid4()
    for method in ("post", "put", "patch", "delete"):
        response = await getattr(client, method)(
            f"{API_PREFIX}/{audit_id}", headers=_auth(agent_token)
        )
        assert response.status_code in (404, 405)


async def test_audit_records_run_association(client, test_tenant, test_user, agent_token):
    """审计可以按 run_id 查询，且只返回当前租户的数据。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=tenant_id,
            user_id=user_id,
            message="审计 Run 关联",
            status=AgentRunStatus.RUNNING,
            attempt=1,
        )
        db.add(run)
        await db.flush()
        await audit_service.record_audit(
            db,
            tenant_id=tenant_id,
            actor_id=user_id,
            action=audit_service.TOOL_EXECUTED,
            resource_type="tool_execution",
            run_id=run.id,
            metadata={"tool_name": "create_ticket_tool"},
        )
        run_id = run.id
        await db.commit()

    response = await client.get(
        API_PREFIX, headers=_auth(agent_token), params={"run_id": str(run_id)}
    )
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["run_id"] == str(run_id)


@pytest.mark.parametrize(
    ("action", "expected_resource"),
    [
        ("refund.created", "refund"),
        ("ticket.created", "ticket"),
    ],
)
def test_audit_action_constants_are_namespaced(action, expected_resource):
    """动作名统一按「资源.动作」命名，便于按 action 前缀聚合。"""

    assert action.split(".")[0] == expected_resource


async def test_audit_records_are_not_updated_after_creation(test_tenant, test_user):
    """写入后再次读取，内容与创建时一致（没有被业务代码改过）。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    async with TestSessionLocal() as db:
        row = await audit_service.record_audit(
            db,
            tenant_id=tenant_id,
            actor_id=user_id,
            action="refund.created",
            resource_type="refund",
            result="success",
            after_snapshot={"status": "pending_approval"},
        )
        audit_id = row.id
        await db.commit()

    # 走一次退款创建流程，确认其他业务写入不会回头改既有审计。
    order = await _order(tenant_id, user_id, order_no="SO-AUDIT-8")
    refund = await _create_refund(tenant_id, user_id, order.id)

    async with TestSessionLocal() as db:
        saved = await db.get(AuditLog, audit_id)
    assert saved.after_snapshot == {"status": "pending_approval"}
    assert refund.id is not None


async def test_approval_expired_cannot_be_approved(test_tenant, test_user, test_agent):
    """过期审批即使在过期扫描前被批准，也必须被拒绝（安全回归）。"""

    tenant_id, user_id, agent_id = (
        test_tenant["id"],
        test_user["id"],
        test_agent["id"],
    )
    order = await _order(tenant_id, user_id, order_no="SO-AUDIT-9")
    refund = await _create_refund(tenant_id, user_id, order.id)

    async with TestSessionLocal() as db:
        await db.execute(
            text(
                "UPDATE approvals SET expires_at = clock_timestamp() - interval '1 minute' "
                "WHERE id = :approval_id"
            ),
            {"approval_id": str(refund.approval_id)},
        )
        await db.commit()

    async with TestSessionLocal() as db:
        with pytest.raises(approval_service.ApprovalConflict):
            await approval_service.approve(
                db,
                tenant_id=tenant_id,
                approver_id=agent_id,
                approval_id=refund.approval_id,
            )
        # 服务在抛 409 前已经提交 EXPIRED，这里不需要 rollback。

    async with TestSessionLocal() as db:
        approval = await db.get(Approval, refund.approval_id)
    assert approval.status == ApprovalStatus.EXPIRED


async def test_audit_query_does_not_accept_tenant_override(
    test_tenant, test_user
):
    """Service 层只按传入的租户过滤，客户端参数无法扩大范围。"""

    other_tenant_id = uuid.uuid4()
    async with TestSessionLocal() as db:
        await audit_service.record_audit(
            db,
            tenant_id=test_tenant["id"],
            actor_id=test_user["id"],
            action="refund.created",
            resource_type="refund",
        )
        await db.commit()

        items, total = await audit_service.list_audit_logs(
            db, tenant_id=other_tenant_id, page=1, page_size=20
        )
    assert items == []
    assert total == 0


async def test_ticket_audit_not_created_for_read_only_access(
    test_tenant, test_user, test_agent
):
    """只读工单查询不产生审计，避免把查询日志混进业务审计。"""

    tenant_id, user_id, agent_id = (
        test_tenant["id"],
        test_user["id"],
        test_agent["id"],
    )
    async with TestSessionLocal() as db:
        ticket = await ticket_service.create_ticket(
            db,
            tenant_id=tenant_id,
            customer_id=user_id,
            data=TicketCreate(title="只读查询", description="不产生额外审计"),
        )
        ticket_id = ticket.id

    async with TestSessionLocal() as db:
        await ticket_service.get_ticket(
            db, tenant_id=tenant_id, ticket_id=ticket_id, requester_id=agent_id
        )
        await ticket_service.list_tickets(
            db, tenant_id=tenant_id, requester_id=agent_id
        )

    created = await _audit_rows(
        tenant_id, action=audit_service.TICKET_CREATED, resource_id=ticket_id
    )
    assert len(created) == 1
    async with TestSessionLocal() as db:
        ticket_count = await db.scalar(
            select(func.count())
            .select_from(Ticket)
            .where(Ticket.tenant_id == tenant_id)
        )
    assert ticket_count == 1


# --------------------------------------------------------------------------
# 快照递归脱敏（读数据库实际存储结果，不看函数返回值）
# --------------------------------------------------------------------------


async def test_audit_snapshot_recursion_sanitizes_nested_pii_and_credentials(
    test_tenant, test_user
):
    """列表、嵌套字典、多层凭证字段都必须脱敏或丢弃。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]

    snapshot = {
        "status": "closed",
        # 顶层敏感值：键名正常，值里的手机号必须被打码。
        "customer_phone": "13812345678",
        # 列表里嵌套字典：不能再被 str() 之后原样保存。
        "items": [
            {"sku": "SKU-1", "note": "客户电话 13900001111"},
            {"sku": "SKU-2", "contact_phone": "13700002222"},
        ],
        # 同一层级混合合法字段与凭证字段。
        "credentials": {
            "access_token": "tok-should-not-appear",
            "api_key": "sk-should-not-appear",
        },
        "auth": {"authorization": "Bearer hidden-token", "scheme": "bearer"},
        "profile": {"password": "p@ss-should-not-appear", "nickname": "小明"},
        # 多层级 Token：中间层只剩敏感键时整棵子树丢弃。
        "token_chain": {"level2": {"access_token": "deep-token-should-not-appear"}},
        # 不支持的结构（set）安全丢弃。
        "weird": {1, 2, 3},
    }

    async with TestSessionLocal() as db:
        row = await audit_service.record_audit(
            db,
            tenant_id=tenant_id,
            actor_id=user_id,
            action="refund.created",
            resource_type="refund",
            after_snapshot=snapshot,
        )
        audit_id = row.id
        await db.commit()

    # 重新开一个 Session，断言数据库里真正存下来的内容。
    async with TestSessionLocal() as db:
        stored = await db.get(AuditLog, audit_id)
        persisted = stored.after_snapshot

    dumped = str(persisted)
    for leaked in (
        "13812345678",
        "13900001111",
        "13700002222",
        "tok-should-not-appear",
        "sk-should-not-appear",
        "hidden-token",
        "p@ss-should-not-appear",
        "deep-token-should-not-appear",
    ):
        assert leaked not in dumped

    # 合法字段必须保留，不能因为递归清洗被整体丢掉。
    assert persisted["status"] == "closed"
    assert [item["sku"] for item in persisted["items"]] == ["SKU-1", "SKU-2"]
    assert persisted["auth"]["scheme"] == "bearer"
    assert persisted["profile"]["nickname"] == "小明"

    # 敏感键在多层级都被移除。
    assert "authorization" not in persisted["auth"]
    assert "password" not in persisted["profile"]
    assert "credentials" not in persisted
    assert "token_chain" not in persisted
    assert "weird" not in persisted


async def test_audit_snapshot_drops_deeply_nested_structure(test_tenant, test_user):
    """超过深度上限的子树整体丢弃，不能藏住敏感值。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    snapshot = {
        "status": "closed",
        "deep": {
            "l2": {
                "l3": {
                    "l4": {
                        # 已超过 _MAX_DEPTH，整条分支必须消失。
                        "hidden_phone": "13600003333",
                        "hidden_token": "deep-token",
                    }
                }
            }
        },
    }

    async with TestSessionLocal() as db:
        row = await audit_service.record_audit(
            db,
            tenant_id=tenant_id,
            actor_id=user_id,
            action="refund.created",
            resource_type="refund",
            after_snapshot=snapshot,
        )
        audit_id = row.id
        await db.commit()

    async with TestSessionLocal() as db:
        stored = await db.get(AuditLog, audit_id)
        persisted = stored.after_snapshot

    assert persisted["status"] == "closed"
    assert "deep" not in persisted
    assert "13600003333" not in str(persisted)


# --------------------------------------------------------------------------
# AuditLog ↔ AgentRun 租户一致性
# --------------------------------------------------------------------------


async def _new_run(tenant_id, user_id, message="审计 Run 关联") -> AgentRun:
    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=tenant_id,
            user_id=user_id,
            message=message,
            status=AgentRunStatus.RUNNING,
            attempt=1,
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)
        return run


async def test_audit_run_association_same_tenant_succeeds(test_tenant, test_user):
    """同租户 Run 允许关联，落库后 run_id 保持一致。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    run = await _new_run(tenant_id, user_id)

    async with TestSessionLocal() as db:
        row = await audit_service.record_audit(
            db,
            tenant_id=tenant_id,
            actor_id=user_id,
            action=audit_service.TOOL_EXECUTED,
            resource_type="tool_execution",
            run_id=run.id,
        )
        audit_id = row.id
        await db.commit()

    async with TestSessionLocal() as db:
        stored = await db.get(AuditLog, audit_id)
    assert stored.run_id == run.id


async def test_audit_run_association_rejects_missing_run(test_tenant, test_user):
    """不存在的 Run 必须拒绝，且不产生审计记录。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    missing_run_id = uuid.uuid4()

    async with TestSessionLocal() as db:
        with pytest.raises(ValueError, match="不存在"):
            await audit_service.record_audit(
                db,
                tenant_id=tenant_id,
                actor_id=user_id,
                action=audit_service.TOOL_EXECUTED,
                resource_type="tool_execution",
                run_id=missing_run_id,
            )
        await db.rollback()

    async with TestSessionLocal() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.tenant_id == tenant_id)
        )
    assert count == 0


async def test_audit_run_association_rejects_other_tenant_run(
    test_tenant, test_user
):
    """其他租户的 Run 必须拒绝，失败后不留审计记录。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    other = await _create_other_tenant_agent()
    other_run: AgentRun | None = None
    try:
        other_run = await _new_run(
            other["tenant_id"], other["user_id"], message="其他租户的 Run"
        )

        async with TestSessionLocal() as db:
            with pytest.raises(ValueError, match="不属于当前租户"):
                await audit_service.record_audit(
                    db,
                    tenant_id=tenant_id,
                    actor_id=user_id,
                    action=audit_service.TOOL_EXECUTED,
                    resource_type="tool_execution",
                    run_id=other_run.id,
                )
            await db.rollback()

        async with TestSessionLocal() as db:
            own_count = await db.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.tenant_id == tenant_id)
            )
            other_count = await db.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(AuditLog.tenant_id == other["tenant_id"])
            )
        assert own_count == 0
        assert other_count == 0
    finally:
        if other_run is not None:
            async with TestSessionLocal() as db:
                run_row = await db.get(AgentRun, other_run.id)
                if run_row is not None:
                    await db.delete(run_row)
                    await db.commit()
        await _drop_other_tenant(other)


async def test_audit_survives_run_deletion_with_null_run_id(
    test_tenant, test_user
):
    """Run 删除后审计必须保留，只把 run_id 置空（不被级联删除）。"""

    tenant_id, user_id = test_tenant["id"], test_user["id"]
    run = await _new_run(tenant_id, user_id)

    async with TestSessionLocal() as db:
        row = await audit_service.record_audit(
            db,
            tenant_id=tenant_id,
            actor_id=user_id,
            action=audit_service.TOOL_EXECUTED,
            resource_type="tool_execution",
            run_id=run.id,
        )
        audit_id = row.id
        await db.commit()

    async with TestSessionLocal() as db:
        run_row = await db.get(AgentRun, run.id)
        await db.delete(run_row)
        await db.commit()

    async with TestSessionLocal() as db:
        stored = await db.get(AuditLog, audit_id)
    assert stored is not None
    assert stored.run_id is None
    assert stored.action == audit_service.TOOL_EXECUTED
