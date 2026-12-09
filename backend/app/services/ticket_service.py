from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditResult
from app.models.role import Role
from app.models.ticket import Ticket
from app.models.user import User
from app.schemas.ticket import TicketCreate, TicketUpdate
from app.services import audit_service

# 工单状态机：key 为当前状态，value 为允许流转到的目标状态集合
# 流转方向单向：open → in_progress → resolved → closed，closed 为终态
ALLOWED_STATUS_TRANSITIONS = {
    "open": {"in_progress"},
    "in_progress": {"resolved"},
    "resolved": {"closed"},
    "closed": set(),
}


async def _save_ticket(db: AsyncSession, ticket: Ticket, *, commit: bool) -> Ticket:
    """写入工单并重新读取数据库生成的字段。

    commit=False 时，flush 会把 SQL 发给数据库，事务仍由调用方管理。
    Worker 用这个模式把工单变更和 Run 成功状态一起提交。
    """

    try:
        if commit:
            await db.commit()
        else:
            await db.flush()
        await db.refresh(ticket)
        return ticket
    except Exception:
        await db.rollback()
        raise


def _ticket_summary(ticket: Ticket) -> dict:
    """审计摘要只放状态类字段：标题和描述可能含客户信息，一律不进审计。"""

    return {
        "status": ticket.status,
        "priority": ticket.priority,
        "assignee_id": str(ticket.assignee_id) if ticket.assignee_id else None,
    }


async def create_ticket(
    db: AsyncSession,
    tenant_id: UUID,
    customer_id: UUID,
    data: TicketCreate,
    *,
    commit: bool = True,
) -> Ticket:
    """创建工单。"""

    ticket = Ticket(
        tenant_id=tenant_id,
        customer_id=customer_id,
        title=data.title,
        description=data.description,
        priority=data.priority,
    )

    db.add(ticket)
    # 先 flush 拿到数据库生成的工单 ID，审计才有可追溯的 resource_id。
    await db.flush()
    await audit_service.record_audit(
        db,
        tenant_id=tenant_id,
        actor_id=customer_id,
        action=audit_service.TICKET_CREATED,
        resource_type="ticket",
        resource_id=ticket.id,
        result=AuditResult.SUCCESS,
        after_snapshot=_ticket_summary(ticket),
    )
    return await _save_ticket(db, ticket, commit=commit)


async def get_ticket(
    db: AsyncSession,
    tenant_id: UUID,
    ticket_id: UUID,
    requester_id: UUID,
) -> Ticket:
    """查询工单，并执行租户与数据范围隔离。"""

    # 检查用户是否属于工单处理人员（staff 可看租户内所有工单，普通用户只能看自己的）
    is_staff = await _is_staff_member(
        db=db,
        tenant_id=tenant_id,
        user_id=requester_id,
    )

    # 基础条件：工单 ID 匹配 + 租户隔离（多租户系统所有查询都必须带 tenant_id）
    conditions = [
        Ticket.id == ticket_id,
        Ticket.tenant_id == tenant_id,
    ]

    # 非工单处理人员只能查询自己创建的工单（数据范围隔离）
    if not is_staff:
        conditions.append(Ticket.customer_id == requester_id)

    statement = select(Ticket).where(*conditions)

    result = await db.execute(statement)
    ticket = result.scalar_one_or_none()

    if ticket is None:
        raise ValueError("工单不存在")

    return ticket


async def list_tickets(
    db: AsyncSession,
    tenant_id: UUID,
    requester_id: UUID,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    priority: str | None = None,
) -> tuple[list[Ticket], int]:
    """分页查询工单，并执行数据范围隔离。"""

    is_staff = await _is_staff_member(
        db=db,
        tenant_id=tenant_id,
        user_id=requester_id,
    )

    # 组装过滤条件：租户隔离是必选项，其余按需追加
    conditions = [Ticket.tenant_id == tenant_id]

    # 非处理人员只能看到自己创建的工单
    if not is_staff:
        conditions.append(Ticket.customer_id == requester_id)

    # 可选过滤：状态、优先级（参数为 None 时不过滤）
    if status is not None:
        conditions.append(Ticket.status == status)

    # 可选过滤：优先级（参数为 None 时不过滤）
    if priority is not None:
        conditions.append(Ticket.priority == priority)

    # 先查总数（用于分页元信息），count 与明细使用相同过滤条件保证一致性
    count_statement = select(func.count()).select_from(Ticket).where(*conditions)

    count_result = await db.execute(count_statement)
    total = count_result.scalar_one()

    # 再查明细页：按创建时间倒序，offset/limit 实现分页
    statement = (
        select(Ticket)
        .where(*conditions)
        .order_by(
            Ticket.created_at.desc(),
            # 同创建时间按 ID 降序，确保最新创建的在最前面
            # 这样可以避免分页时的随机排序问题，确保每次分页结果是一致的
            Ticket.id.desc(),
        )
        .offset((page - 1) * page_size)
        .limit(page_size)
    )

    result = await db.execute(statement)
    tickets = list(result.scalars().all())

    return tickets, total


async def update_ticket(
    db: AsyncSession,
    tenant_id: UUID,
    ticket_id: UUID,
    data: TicketUpdate,
    requester_id: UUID,
    *,
    commit: bool = True,
) -> Ticket:
    """更新工单基本信息，仅允许工单处理人员操作。"""

    await _require_staff_member(
        db=db,
        tenant_id=tenant_id,
        user_id=requester_id,
    )

    # 先经 get_ticket 查询（其内部同样做了租户隔离与数据范围校验）
    ticket = await get_ticket(
        db=db,
        tenant_id=tenant_id,
        ticket_id=ticket_id,
        requester_id=requester_id,
    )

    # exclude_unset: 只取请求中显式传入的字段（PATCH 部分更新语义）
    # exclude_none: 跳过显式传 null 的字段
    update_data = data.model_dump(
        exclude_unset=True,
        exclude_none=True,
    )

    if not update_data:
        raise ValueError("至少需要提供一个要更新的字段")

    # 变更前摘要必须在 setattr 之前抓，否则 before/after 会变成同一份。
    before_snapshot = _ticket_summary(ticket)
    # 逐字段 setattr，只更新请求中出现的字段
    for field, value in update_data.items():
        setattr(ticket, field, value)

    await audit_service.record_audit(
        db,
        tenant_id=tenant_id,
        actor_id=requester_id,
        action=audit_service.TICKET_UPDATED,
        resource_type="ticket",
        resource_id=ticket.id,
        result=AuditResult.SUCCESS,
        before_snapshot=before_snapshot,
        after_snapshot=_ticket_summary(ticket),
        # 只记录改了哪些字段名，不记录字段值。
        metadata={"fields": sorted(update_data)},
    )
    return await _save_ticket(db, ticket, commit=commit)


async def assign_ticket(
    db: AsyncSession,
    tenant_id: UUID,
    ticket_id: UUID,
    assignee_id: UUID,
    requester_id: UUID,
) -> Ticket:
    """分配工单处理人。"""

    # 检查用户是否属于工单处理人员
    await _require_staff_member(
        db=db,
        tenant_id=tenant_id,
        user_id=requester_id,
    )

    ticket = await get_ticket(
        db=db,
        tenant_id=tenant_id,
        ticket_id=ticket_id,
        requester_id=requester_id,
    )

    # 验证被指派人：必须同租户、已激活、且拥有处理工单的角色
    # 通过 User.roles relationship（经 user_role 中间表）联查角色
    statement = (
        select(User)
        .join(User.roles)
        .where(
            User.id == assignee_id,
            User.tenant_id == tenant_id,
            Role.tenant_id == tenant_id,
            User.is_active.is_(True),
            Role.code.in_(["agent", "supervisor", "admin"]),
        )
    )

    result = await db.execute(statement)
    # unique()：联表查询可能产生重复行（多角色命中），去重后取单个对象
    assignee = result.unique().scalar_one_or_none()

    if assignee is None:
        raise ValueError("处理人不存在、已停用或不具备处理工单的角色")

    before_snapshot = _ticket_summary(ticket)
    ticket.assignee_id = assignee.id

    await audit_service.record_audit(
        db,
        tenant_id=tenant_id,
        actor_id=requester_id,
        action=audit_service.TICKET_ASSIGNED,
        resource_type="ticket",
        resource_id=ticket.id,
        result=AuditResult.SUCCESS,
        before_snapshot=before_snapshot,
        after_snapshot=_ticket_summary(ticket),
    )

    try:
        await db.commit()
        await db.refresh(ticket)
        return ticket
    except Exception:
        await db.rollback()
        raise


async def delete_ticket(
    db: AsyncSession,
    tenant_id: UUID,
    ticket_id: UUID,
    requester_id: UUID,
) -> None:
    """删除当前租户的工单。"""

    # 检查用户是否属于工单处理人员
    await _require_staff_member(
        db=db,
        tenant_id=tenant_id,
        user_id=requester_id,
    )

    ticket = await get_ticket(
        db=db,
        tenant_id=tenant_id,
        ticket_id=ticket_id,
        requester_id=requester_id,
    )

    try:
        # 删除前先留痕，审计与删除同事务：审计写不进去就不允许删成功。
        await audit_service.record_audit(
            db,
            tenant_id=tenant_id,
            actor_id=requester_id,
            action=audit_service.TICKET_DELETED,
            resource_type="ticket",
            resource_id=ticket.id,
            result=AuditResult.SUCCESS,
            before_snapshot=_ticket_summary(ticket),
        )
        await db.delete(ticket)
        await db.commit()
    except Exception:
        await db.rollback()
        raise


async def change_ticket_status(
    db: AsyncSession,
    tenant_id: UUID,
    ticket_id: UUID,
    new_status: str,
    requester_id: UUID,
    *,
    commit: bool = True,
) -> Ticket:
    """按照状态机规则变更工单状态。"""

    # 检查用户是否属于工单处理人员
    await _require_staff_member(
        db=db,
        tenant_id=tenant_id,
        user_id=requester_id,
    )

    ticket = await get_ticket(
        db=db,
        tenant_id=tenant_id,
        ticket_id=ticket_id,
        requester_id=requester_id,
    )

    # 查状态机：当前状态允许流转的目标状态集合
    allowed_statuses = ALLOWED_STATUS_TRANSITIONS[ticket.status]

    # 目标状态不在允许集合内 → 拒绝（如 closed 是终态，不允许再变更）
    if new_status not in allowed_statuses:
        raise ValueError(f"不允许将工单状态从 {ticket.status} 变更为 {new_status}")

    before_snapshot = _ticket_summary(ticket)
    ticket.status = new_status

    await audit_service.record_audit(
        db,
        tenant_id=tenant_id,
        actor_id=requester_id,
        action=audit_service.TICKET_STATUS_CHANGED,
        resource_type="ticket",
        resource_id=ticket.id,
        result=AuditResult.SUCCESS,
        before_snapshot=before_snapshot,
        after_snapshot=_ticket_summary(ticket),
    )

    return await _save_ticket(db, ticket, commit=commit)


async def _is_staff_member(
    db: AsyncSession,
    tenant_id: UUID,
    user_id: UUID,
) -> bool:
    """判断用户是否属于工单处理人员。"""

    # 联查 user_role 中间表，检查用户在该租户下是否拥有处理工单的角色
    # limit(1)：只需要判断"有没有"，命中一条即可提前结束扫描
    statement = (
        select(Role.name)
        .join(Role.users)
        .where(
            User.id == user_id,
            User.tenant_id == tenant_id,
            Role.tenant_id == tenant_id,
            User.is_active.is_(True),
            Role.code.in_(["agent", "supervisor", "admin"]),
        )
        .limit(1)
    )

    result = await db.execute(statement)
    return result.scalar_one_or_none() is not None


async def _require_staff_member(
    db: AsyncSession,
    tenant_id: UUID,
    user_id: UUID,
) -> None:
    """要求当前用户必须是工单处理人员。"""

    if not await _is_staff_member(db, tenant_id, user_id):
        raise ValueError("只有工单处理人员才能执行此操作")
