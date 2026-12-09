import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from app.core.security import create_access_token, hash_password
from app.models.agent_run import AgentRun
from app.models.approval import Approval
from app.models.audit_log import AuditLog
from app.models.complaint import Complaint, ComplaintAction
from app.models.exchange import Exchange
from app.models.external_operation import ExternalOperation, OutboxEvent
from app.models.inventory import InventoryReservation, InventoryStock
from app.models.knowledge import Document
from app.models.order import Order, OrderItem
from app.models.permission import Permission
from app.models.refund import Refund
from app.models.role import Role
from app.models.role_permission import RolePermission
from app.models.tenant import Tenant
from app.models.ticket import Ticket
from app.models.user import User
from app.models.user_role import UserRole
from app.models.workflow import AfterSalesWorkflow
from tests.fixtures.database import TestSessionLocal

TICKET_PERMISSIONS = [
    ("工单读取", "ticket:read"),
    ("工单创建", "ticket:create"),
    ("工单更新", "ticket:update"),
    ("工单删除", "ticket:delete"),
    ("Agent 审批", "agent:approve"),
    ("订单读取", "order:read"),
    ("退款读取", "refund:read"),
    ("退款创建", "refund:create"),
    ("换货读取", "exchange:read"),
    ("换货创建", "exchange:create"),
    ("投诉读取", "complaint:read"),
    ("投诉创建", "complaint:create"),
    ("投诉处理", "complaint:update"),
    ("知识库读取", "knowledge:read"),
    ("知识库管理", "knowledge:manage"),
    ("执行轨迹查看", "agent:trace"),
    ("Checkpoint 只读查看", "agent:trace:checkpoint"),
    ("审计日志查询", "audit:read"),
]

CUSTOMER_PERMISSIONS = [
    "ticket:read",
    "ticket:create",
    "order:read",
    "refund:read",
    "refund:create",
    "exchange:read",
    "exchange:create",
    "complaint:read",
    "complaint:create",
    "knowledge:read",
    "agent:trace",
]

AGENT_PERMISSIONS = [
    "ticket:read",
    "ticket:create",
    "ticket:update",
    "ticket:delete",
    "agent:approve",
    "order:read",
    "refund:read",
    "refund:create",
    "exchange:read",
    "exchange:create",
    "complaint:read",
    "complaint:create",
    "complaint:update",
    "knowledge:read",
    "knowledge:manage",
    "agent:trace",
    "agent:trace:checkpoint",
    "audit:read",
]


async def get_or_create_permission(db, name: str, code: str) -> Permission:
    result = await db.execute(select(Permission).where(Permission.code == code))
    permission = result.scalar_one_or_none()

    if permission is None:
        permission = Permission(name=name, code=code)
        db.add(permission)
        await db.flush()

    return permission


@pytest_asyncio.fixture(loop_scope="function")
async def test_tenant():
    """创建独立测试租户，并预置 customer 和 agent 角色。"""

    async with TestSessionLocal() as db:
        tenant_code = f"pytest-{uuid.uuid4().hex[:12]}"

        tenant = Tenant(
            name="自动化测试企业",
            code=tenant_code,
        )
        db.add(tenant)
        await db.flush()

        customer_role = Role(
            tenant_id=tenant.id,
            name="客户",
            code="customer",
        )

        agent_role = Role(
            tenant_id=tenant.id,
            name="客服",
            code="agent",
        )

        db.add_all([customer_role, agent_role])
        await db.flush()

        permissions = {}

        for name, code in TICKET_PERMISSIONS:
            permissions[code] = await get_or_create_permission(
                db,
                name,
                code,
            )

        # 客户拥有读取和创建工单、订单与售后申请权限
        for code in CUSTOMER_PERMISSIONS:
            db.add(
                RolePermission(
                    role_id=customer_role.id,
                    permission_id=permissions[code].id,
                )
            )

        # 客服拥有全部工单权限、独立审批权限与售后处理权限
        for code in AGENT_PERMISSIONS:
            db.add(
                RolePermission(
                    role_id=agent_role.id,
                    permission_id=permissions[code].id,
                )
            )

        await db.commit()

        tenant_id = tenant.id
        customer_role_id = customer_role.id
        agent_role_id = agent_role.id

    yield {
        "id": tenant_id,
        "code": tenant_code,
        "customer_role_id": customer_role_id,
        "agent_role_id": agent_role_id,
    }

    async with TestSessionLocal() as db:
        # 清理顺序按照外键依赖关系进行
        await db.execute(delete(AgentRun).where(AgentRun.tenant_id == tenant_id))
        # 业务审批不依赖 AgentRun，必须独立清理（否则阻塞用户/租户删除）。
        await db.execute(delete(Approval).where(Approval.tenant_id == tenant_id))
        # 审计记录引用用户与 Run，必须在删用户/租户之前清理。
        await db.execute(
            delete(AuditLog).where(AuditLog.tenant_id == tenant_id)
        )

        # 第十二章售后业务数据
        await db.execute(
            delete(AfterSalesWorkflow).where(
                AfterSalesWorkflow.tenant_id == tenant_id
            )
        )
        await db.execute(
            delete(OutboxEvent).where(OutboxEvent.tenant_id == tenant_id)
        )
        await db.execute(
            delete(ExternalOperation).where(ExternalOperation.tenant_id == tenant_id)
        )
        await db.execute(delete(Refund).where(Refund.tenant_id == tenant_id))
        await db.execute(delete(Exchange).where(Exchange.tenant_id == tenant_id))
        await db.execute(
            delete(ComplaintAction).where(ComplaintAction.tenant_id == tenant_id)
        )
        await db.execute(delete(Complaint).where(Complaint.tenant_id == tenant_id))
        await db.execute(
            delete(InventoryReservation).where(
                InventoryReservation.tenant_id == tenant_id
            )
        )
        await db.execute(
            delete(InventoryStock).where(InventoryStock.tenant_id == tenant_id)
        )
        await db.execute(delete(OrderItem).where(OrderItem.tenant_id == tenant_id))
        await db.execute(delete(Order).where(Order.tenant_id == tenant_id))

        # 知识库：删除文档会级联清理版本、切片与摄取任务。
        await db.execute(delete(Document).where(Document.tenant_id == tenant_id))

        # 1. 工单
        await db.execute(delete(Ticket).where(Ticket.tenant_id == tenant_id))

        # 2. 角色权限关联
        await db.execute(
            delete(RolePermission).where(
                RolePermission.role_id.in_([customer_role_id, agent_role_id])
            )
        )

        # 3. 用户角色关联
        await db.execute(delete(UserRole).where(UserRole.tenant_id == tenant_id))

        # 4. 用户
        await db.execute(delete(User).where(User.tenant_id == tenant_id))

        # 5. 角色
        await db.execute(delete(Role).where(Role.tenant_id == tenant_id))

        # 6. 租户
        tenant = await db.get(Tenant, tenant_id)
        if tenant is not None:
            await db.delete(tenant)

        await db.commit()


async def create_test_user(
    tenant_id,
    tenant_code,
    role_id,
    username: str,
    email: str,
):
    """创建测试用户，并绑定指定角色。"""

    async with TestSessionLocal() as db:
        user = User(
            tenant_id=tenant_id,
            username=username,
            email=email,
            password=hash_password("TestPassword123"),
            is_active=True,
        )

        db.add(user)
        await db.flush()

        db.add(
            UserRole(
                tenant_id=tenant_id,
                user_id=user.id,
                role_id=role_id,
            )
        )

        await db.commit()

        user_id = user.id

    return {
        "id": user_id,
        "tenant_id": tenant_id,
        "tenant_code": tenant_code,
        "username": username,
        "email": email,
    }


@pytest_asyncio.fixture(loop_scope="function")
async def test_user(test_tenant):
    """创建客户测试用户。"""

    return await create_test_user(
        tenant_id=test_tenant["id"],
        tenant_code=test_tenant["code"],
        role_id=test_tenant["customer_role_id"],
        username="pytest_customer",
        email="pytest_customer@example.com",
    )


@pytest_asyncio.fixture(loop_scope="function")
async def test_agent(test_tenant):
    """创建客服测试用户。"""

    return await create_test_user(
        tenant_id=test_tenant["id"],
        tenant_code=test_tenant["code"],
        role_id=test_tenant["agent_role_id"],
        username="pytest_agent",
        email="pytest_agent@example.com",
    )


@pytest.fixture
def test_token(test_user):
    """生成客户 JWT。"""

    return create_access_token(
        user_id=str(test_user["id"]),
        tenant_id=str(test_user["tenant_id"]),
    )


@pytest.fixture
def agent_token(test_agent):
    """生成客服 JWT。"""

    return create_access_token(
        user_id=str(test_agent["id"]),
        tenant_id=str(test_agent["tenant_id"]),
    )
