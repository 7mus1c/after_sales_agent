import uuid

import pytest
from app.models.tenant import Tenant
from app.models.ticket import Ticket
from app.models.user import User
from app.schemas.ticket import TicketCreate, TicketUpdate
from app.services.ticket_service import (
    change_ticket_status,
    create_ticket,
    get_ticket,
    list_tickets,
    update_ticket,
)
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from tests.fixtures.auth import create_test_user
from tests.fixtures.database import TestSessionLocal


@pytest.mark.asyncio
async def test_create_ticket_without_assignee(test_tenant, test_user):
    """测试创建工单，并允许处理人暂时为空。"""

    ticket_id = None

    try:
        async with TestSessionLocal() as db:
            ticket = Ticket(
                tenant_id=test_tenant["id"],
                customer_id=test_user["id"],
                title="测试工单",
                description="这是一个用于验证数据库模型的测试工单。",
            )

            db.add(ticket)
            await db.commit()
            await db.refresh(ticket)

            ticket_id = ticket.id

            assert ticket.id is not None
            assert ticket.tenant_id == test_tenant["id"]
            assert ticket.customer_id == test_user["id"]
            assert ticket.assignee_id is None
            assert ticket.status == "open"
            assert ticket.priority == "medium"

    finally:
        # 必须先删除工单，再由 test_tenant fixture 清理用户和租户。
        if ticket_id is not None:
            async with TestSessionLocal() as db:
                await db.execute(delete(Ticket).where(Ticket.id == ticket_id))
                await db.commit()


@pytest.mark.asyncio
async def test_ticket_rejects_cross_tenant_customer(test_tenant, test_user):
    """测试工单不能关联其他租户的客户。"""

    second_tenant = None
    second_user = None

    try:
        async with TestSessionLocal() as db:
            # 创建第二个租户
            second_tenant = Tenant(
                name="第二个测试企业",
                code=f"pytest-{uuid.uuid4().hex[:12]}",
            )
            db.add(second_tenant)
            await db.flush()

            # 创建属于第二个租户的用户
            second_user = User(
                tenant_id=second_tenant.id,
                username="second_tenant_user",
                email=f"{uuid.uuid4().hex[:12]}@example.com",
                password="test-password",
                is_active=True,
            )
            db.add(second_user)
            await db.commit()

            second_tenant_id = second_tenant.id
            second_user_id = second_user.id

        # 使用第一个租户的 tenant_id，
        # 却关联第二个租户的 customer_id。
        async with TestSessionLocal() as db:
            ticket = Ticket(
                tenant_id=test_tenant["id"],
                customer_id=second_user_id,
                title="跨租户测试工单",
                description="这个工单不应该创建成功。",
            )

            db.add(ticket)

            with pytest.raises(IntegrityError):
                await db.commit()

            await db.rollback()

    finally:
        # 清理第二个租户及用户
        async with TestSessionLocal() as db:
            if second_user is not None:
                await db.delete(second_user)

            if second_tenant is not None:
                tenant = await db.get(Tenant, second_tenant_id)
                if tenant is not None:
                    await db.delete(tenant)

            await db.commit()


@pytest.mark.asyncio
async def test_ticket_rejects_cross_tenant_assignee(test_tenant, test_user):
    """测试工单不能分配给其他租户的员工。"""

    second_tenant = None
    second_user = None

    try:
        async with TestSessionLocal() as db:
            # 创建第二个租户
            second_tenant = Tenant(
                name="第二个测试企业",
                code=f"pytest-{uuid.uuid4().hex[:12]}",
            )
            db.add(second_tenant)
            await db.flush()

            # 创建第二个租户的员工
            second_user = User(
                tenant_id=second_tenant.id,
                username="second_tenant_agent",
                email=f"{uuid.uuid4().hex[:12]}@example.com",
                password="test-password",
                is_active=True,
            )
            db.add(second_user)
            await db.commit()

            second_user_id = second_user.id

        # 租户 A 的工单，尝试分配给租户 B 的员工
        async with TestSessionLocal() as db:
            ticket = Ticket(
                tenant_id=test_tenant["id"],
                customer_id=test_user["id"],
                assignee_id=second_user_id,
                title="跨租户处理人测试",
                description="不允许分配给其他租户的员工。",
            )

            db.add(ticket)

            with pytest.raises(IntegrityError):
                await db.commit()

            await db.rollback()

    finally:
        async with TestSessionLocal() as db:
            if second_user is not None:
                await db.delete(second_user)

            if second_tenant is not None:
                tenant = await db.get(Tenant, second_tenant.id)
                if tenant is not None:
                    await db.delete(tenant)

            await db.commit()


@pytest.mark.asyncio
async def test_ticket_rejects_invalid_status(test_tenant, test_user):
    """测试数据库拒绝非法工单状态。"""

    async with TestSessionLocal() as db:
        ticket = Ticket(
            tenant_id=test_tenant["id"],
            customer_id=test_user["id"],
            title="非法状态测试",
            description="测试数据库 CHECK 约束。",
            status="invalid_status",
        )

        db.add(ticket)

        with pytest.raises(IntegrityError):
            await db.commit()

        await db.rollback()


@pytest.mark.asyncio
async def test_ticket_rejects_invalid_priority(test_tenant, test_user):
    """测试数据库拒绝非法工单优先级。"""

    async with TestSessionLocal() as db:
        ticket = Ticket(
            tenant_id=test_tenant["id"],
            customer_id=test_user["id"],
            title="非法优先级测试",
            description="测试数据库 CHECK 约束。",
            priority="invalid_priority",
        )

        db.add(ticket)

        with pytest.raises(IntegrityError):
            await db.commit()

        await db.rollback()


@pytest.mark.asyncio
async def test_customer_can_only_view_own_ticket(
    test_tenant,
    test_user,
    test_agent,
):
    """客户只能查看自己创建的工单。"""

    async with TestSessionLocal() as db:
        ticket = await create_ticket(
            db=db,
            tenant_id=test_tenant["id"],
            customer_id=test_user["id"],
            data=TicketCreate(
                title="客户自己的工单",
                description="测试客户工单访问范围",
            ),
        )

        # 客户可以查看自己的工单
        result = await get_ticket(
            db=db,
            tenant_id=test_tenant["id"],
            ticket_id=ticket.id,
            requester_id=test_user["id"],
        )

        assert result.id == ticket.id

        # 创建另一个客户
        another_customer = await create_test_user(
            tenant_id=test_tenant["id"],
            tenant_code=test_tenant["code"],
            role_id=test_tenant["customer_role_id"],
            username="another_customer",
            email="another_customer@example.com",
        )

        # 另一个客户不能查看该工单
        with pytest.raises(ValueError, match="工单不存在"):
            await get_ticket(
                db=db,
                tenant_id=test_tenant["id"],
                ticket_id=ticket.id,
                requester_id=another_customer["id"],
            )


@pytest.mark.asyncio
async def test_agent_can_view_tenant_ticket(
    test_tenant,
    test_user,
    test_agent,
):
    """客服可以查看当前租户内的客户工单。"""

    async with TestSessionLocal() as db:
        ticket = await create_ticket(
            db=db,
            tenant_id=test_tenant["id"],
            customer_id=test_user["id"],
            data=TicketCreate(
                title="需要客服处理的工单",
                description="验证客服访问权限",
            ),
        )

        result = await get_ticket(
            db=db,
            tenant_id=test_tenant["id"],
            ticket_id=ticket.id,
            requester_id=test_agent["id"],
        )

        assert result.id == ticket.id


@pytest.mark.asyncio
async def test_customer_cannot_update_ticket(
    test_tenant,
    test_user,
):
    """客户不能直接修改工单。"""

    async with TestSessionLocal() as db:
        ticket = await create_ticket(
            db=db,
            tenant_id=test_tenant["id"],
            customer_id=test_user["id"],
            data=TicketCreate(
                title="待修改工单",
                description="测试客户修改限制",
            ),
        )

        with pytest.raises(
            ValueError,
            match="只有工单处理人员才能执行此操作",
        ):
            await update_ticket(
                db=db,
                tenant_id=test_tenant["id"],
                ticket_id=ticket.id,
                data=TicketUpdate(title="客户尝试修改"),
                requester_id=test_user["id"],
            )


@pytest.mark.asyncio
async def test_agent_can_update_ticket(
    test_tenant,
    test_user,
    test_agent,
):
    """客服可以修改工单标题。"""

    async with TestSessionLocal() as db:
        ticket = await create_ticket(
            db=db,
            tenant_id=test_tenant["id"],
            customer_id=test_user["id"],
            data=TicketCreate(
                title="原始标题",
                description="测试客服修改工单",
            ),
        )

        updated_ticket = await update_ticket(
            db=db,
            tenant_id=test_tenant["id"],
            ticket_id=ticket.id,
            data=TicketUpdate(title="修改后的标题"),
            requester_id=test_agent["id"],
        )

        assert updated_ticket.title == "修改后的标题"


@pytest.mark.asyncio
async def test_ticket_status_transition(
    test_tenant,
    test_user,
    test_agent,
):
    """工单状态必须按照允许的状态流转。"""

    async with TestSessionLocal() as db:
        ticket = await create_ticket(
            db=db,
            tenant_id=test_tenant["id"],
            customer_id=test_user["id"],
            data=TicketCreate(
                title="状态流转测试",
                description="测试工单状态机",
            ),
        )

        # open -> in_progress：合法
        ticket = await change_ticket_status(
            db=db,
            tenant_id=test_tenant["id"],
            ticket_id=ticket.id,
            new_status="in_progress",
            requester_id=test_agent["id"],
        )

        assert ticket.status == "in_progress"

        # in_progress -> closed：不允许跳过 resolved
        with pytest.raises(ValueError, match="不允许将工单状态"):
            await change_ticket_status(
                db=db,
                tenant_id=test_tenant["id"],
                ticket_id=ticket.id,
                new_status="closed",
                requester_id=test_agent["id"],
            )


@pytest.mark.asyncio
async def test_customer_cannot_change_ticket_status(
    test_tenant,
    test_user,
):
    """客户不能执行工单状态变更。"""

    async with TestSessionLocal() as db:
        ticket = await create_ticket(
            db=db,
            tenant_id=test_tenant["id"],
            customer_id=test_user["id"],
            data=TicketCreate(
                title="客户状态修改测试",
                description="客户不能直接改变工单状态",
            ),
        )

        with pytest.raises(
            ValueError,
            match="只有工单处理人员才能执行此操作",
        ):
            await change_ticket_status(
                db=db,
                tenant_id=test_tenant["id"],
                ticket_id=ticket.id,
                new_status="in_progress",
                requester_id=test_user["id"],
            )


@pytest.mark.asyncio
async def test_list_tickets_pagination(
    test_tenant,
    test_user,
    test_agent,
):
    """工单列表支持分页，并返回总数。"""

    async with TestSessionLocal() as db:
        for index in range(3):
            await create_ticket(
                db=db,
                tenant_id=test_tenant["id"],
                customer_id=test_user["id"],
                data=TicketCreate(
                    title=f"分页测试工单 {index}",
                    description="测试分页查询",
                ),
            )

        items, total = await list_tickets(
            db=db,
            tenant_id=test_tenant["id"],
            requester_id=test_agent["id"],
            page=1,
            page_size=2,
        )

        assert total == 3
        assert len(items) == 2


@pytest.mark.asyncio
async def test_list_tickets_filter_by_status(
    test_tenant,
    test_user,
    test_agent,
):
    """工单列表支持按状态筛选。"""

    async with TestSessionLocal() as db:
        ticket = await create_ticket(
            db=db,
            tenant_id=test_tenant["id"],
            customer_id=test_user["id"],
            data=TicketCreate(
                title="状态筛选测试",
                description="测试按状态查询",
            ),
        )

        await change_ticket_status(
            db=db,
            tenant_id=test_tenant["id"],
            ticket_id=ticket.id,
            new_status="in_progress",
            requester_id=test_agent["id"],
        )

        items, total = await list_tickets(
            db=db,
            tenant_id=test_tenant["id"],
            requester_id=test_agent["id"],
            status="in_progress",
        )

        assert total == 1
        assert all(item.status == "in_progress" for item in items)
