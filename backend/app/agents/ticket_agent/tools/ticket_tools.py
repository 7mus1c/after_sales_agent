from contextlib import asynccontextmanager
from typing import Literal
from uuid import UUID

from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel, Field

from app.agents.ticket_agent.approval_gate import run_side_effect_tool
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.schemas.ticket import TicketCreate, TicketUpdate
from app.services import ticket_service
from app.services.permission_service import get_user_permissions


class GetTicketInput(BaseModel):
    """查询工单的模型可见参数。"""

    ticket_id: UUID = Field(description="需要查询的工单 UUID")


class ListTicketsInput(BaseModel):
    """查询工单列表的模型可见参数。"""

    page: int = Field(default=1, ge=1, description="页码")
    page_size: int = Field(
        default=20,
        ge=1,
        le=100,
        description="每页数量，最大 100",
    )
    status: (
        Literal[
            "open",
            "in_progress",
            "resolved",
            "closed",
        ]
        | None
    ) = Field(
        default=None,
        description="工单状态，可选",
    )
    priority: (
        Literal[
            "low",
            "medium",
            "high",
            "urgent",
        ]
        | None
    ) = Field(
        default=None,
        description="工单优先级，可选",
    )


class CreateTicketInput(BaseModel):
    """创建工单的模型可见参数。"""

    title: str = Field(
        min_length=1,
        max_length=200,
        description="工单标题",
    )
    description: str = Field(
        min_length=1,
        max_length=5000,
        description="工单详细描述",
    )
    priority: Literal["low", "medium", "high", "urgent"] = Field(
        default="medium",
        description="工单优先级",
    )


class UpdateTicketInput(BaseModel):
    """更新工单的模型可见参数。"""

    ticket_id: UUID = Field(description="需要更新的工单 UUID")
    title: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="新的工单标题",
    )
    description: str | None = Field(
        default=None,
        min_length=1,
        max_length=5000,
        description="新的工单描述",
    )
    priority: Literal["low", "medium", "high", "urgent"] | None = Field(
        default=None,
        description="新的工单优先级",
    )


class ChangeTicketStatusInput(BaseModel):
    """变更工单状态的模型可见参数。"""

    ticket_id: UUID = Field(description="需要变更的工单 UUID")
    new_status: Literal[
        "open",
        "in_progress",
        "resolved",
        "closed",
    ] = Field(description="目标工单状态")


@asynccontextmanager
async def _tool_session(context: TicketAgentContext):
    """读取类工具使用的 Session：后台 Run 用短事务，同步聊天用请求会话。"""

    if context.run_id is not None:
        if context.session_factory is None:
            raise RuntimeError("后台 Run 的工具调用缺少 session_factory。")
        async with context.session_factory() as db:
            yield db
    else:
        if context.db is None:
            raise RuntimeError("同步聊天缺少请求级 Session。")
        yield context.db


async def _require_ticket_permission(
    context: TicketAgentContext,
    permission_code: str,
) -> None:
    """检查当前用户是否拥有指定工单权限。"""

    async with _tool_session(context) as db:
        await _require_ticket_permission_on(db, context, permission_code)


async def _require_ticket_permission_on(
    db,
    context: TicketAgentContext,
    permission_code: str,
) -> None:
    """在指定 Session 上检查权限：有副作用的工具在独立短事务里执行。"""

    permissions = await get_user_permissions(
        db=db,
        user_id=context.user_id,
        tenant_id=context.tenant_id,
    )

    if permission_code not in permissions:
        raise PermissionError("你没有权限执行此工单操作")


def _permission_denied() -> dict:
    """构造统一的权限不足结果。"""

    return {
        "success": False,
        "error": "你没有权限执行此工单操作",
        "error_type": "permission_denied",
    }


def _business_error(exc: ValueError) -> dict:
    """构造统一的业务错误结果。"""

    return {
        "success": False,
        "error": str(exc),
        "error_type": "business_error",
    }


@tool(args_schema=GetTicketInput)
async def get_ticket_tool(
    ticket_id: UUID,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """查询工单详情，返回工单状态、优先级和处理信息。"""

    context = runtime.context

    try:
        async with context.db_lock, _tool_session(context) as db:
            await _require_ticket_permission_on(db, context, "ticket:read")

            ticket = await ticket_service.get_ticket(
                db=db,
                tenant_id=context.tenant_id,
                ticket_id=ticket_id,
                requester_id=context.user_id,
            )
            context.ticket_ids.add(ticket.id)

            return {
                "success": True,
                "ticket": {
                    "id": str(ticket.id),
                    "title": ticket.title,
                    "description": ticket.description,
                    "status": ticket.status,
                    "priority": ticket.priority,
                    "customer_id": str(ticket.customer_id),
                    "assignee_id": (
                        str(ticket.assignee_id) if ticket.assignee_id else None
                    ),
                },
            }

    except PermissionError:
        return _permission_denied()
    except ValueError as exc:
        return _business_error(exc)


@tool(args_schema=ListTicketsInput)
async def list_tickets_tool(
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    priority: str | None = None,
    *,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """查询当前用户有权访问的工单列表。"""

    context = runtime.context

    try:
        async with context.db_lock, _tool_session(context) as db:
            await _require_ticket_permission_on(db, context, "ticket:read")

            tickets, total = await ticket_service.list_tickets(
                db=db,
                tenant_id=context.tenant_id,
                requester_id=context.user_id,
                page=page,
                page_size=page_size,
                status=status,
                priority=priority,
            )

            return {
                "success": True,
                "items": [
                    {
                        "id": str(ticket.id),
                        "title": ticket.title,
                        "status": ticket.status,
                        "priority": ticket.priority,
                        "created_at": ticket.created_at.isoformat(),
                    }
                    for ticket in tickets
                ],
                "total": total,
                "page": page,
                "page_size": page_size,
            }

    except PermissionError:
        return _permission_denied()
    except ValueError as exc:
        return _business_error(exc)


@tool(args_schema=CreateTicketInput)
async def create_ticket_tool(
    title: str,
    description: str,
    priority: Literal["low", "medium", "high", "urgent"] = "medium",
    *,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """根据用户提供的信息创建售后工单。"""

    context = runtime.context

    async def action(db, arguments: dict, commit: bool) -> dict:
        await _require_ticket_permission_on(db, context, "ticket:create")

        data = CreateTicketInput(**arguments)
        ticket = await ticket_service.create_ticket(
            db=db,
            tenant_id=context.tenant_id,
            customer_id=context.user_id,
            data=TicketCreate(
                title=data.title,
                description=data.description,
                priority=data.priority,
            ),
            commit=commit,
        )

        return {
            "success": True,
            "ticket": {
                "id": str(ticket.id),
                "title": ticket.title,
                "status": ticket.status,
                "priority": ticket.priority,
            },
        }

    async with context.db_lock:
        return await run_side_effect_tool(
            context,
            tool_name="create_ticket_tool",
            tool_call_id=runtime.tool_call_id,
            arguments={
                "title": title,
                "description": description,
                "priority": priority,
            },
            action=action,
        )


@tool(args_schema=UpdateTicketInput)
async def update_ticket_tool(
    ticket_id: UUID,
    title: str | None = None,
    description: str | None = None,
    priority: Literal["low", "medium", "high", "urgent"] | None = None,
    *,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """更新指定工单的标题、描述或优先级。"""

    context = runtime.context

    async def action(db, arguments: dict, commit: bool) -> dict:
        await _require_ticket_permission_on(db, context, "ticket:update")

        data = UpdateTicketInput(**arguments)
        ticket = await ticket_service.update_ticket(
            db=db,
            tenant_id=context.tenant_id,
            ticket_id=data.ticket_id,
            data=TicketUpdate(
                title=data.title,
                description=data.description,
                priority=data.priority,
            ),
            requester_id=context.user_id,
            commit=commit,
        )

        return {
            "success": True,
            "ticket": {
                "id": str(ticket.id),
                "title": ticket.title,
                "status": ticket.status,
                "priority": ticket.priority,
            },
        }

    async with context.db_lock:
        return await run_side_effect_tool(
            context,
            tool_name="update_ticket_tool",
            tool_call_id=runtime.tool_call_id,
            arguments={
                "ticket_id": str(ticket_id),
                "title": title,
                "description": description,
                "priority": priority,
            },
            action=action,
        )


@tool(args_schema=ChangeTicketStatusInput)
async def change_ticket_status_tool(
    ticket_id: UUID,
    new_status: Literal[
        "open",
        "in_progress",
        "resolved",
        "closed",
    ],
    *,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """变更工单状态，遵循既定状态流转规则。"""

    context = runtime.context

    async def action(db, arguments: dict, commit: bool) -> dict:
        await _require_ticket_permission_on(db, context, "ticket:update")

        data = ChangeTicketStatusInput(**arguments)
        ticket = await ticket_service.change_ticket_status(
            db=db,
            tenant_id=context.tenant_id,
            ticket_id=data.ticket_id,
            new_status=data.new_status,
            requester_id=context.user_id,
            commit=commit,
        )

        return {
            "success": True,
            "ticket": {
                "id": str(ticket.id),
                "title": ticket.title,
                "status": ticket.status,
                "priority": ticket.priority,
            },
        }

    async with context.db_lock:
        return await run_side_effect_tool(
            context,
            tool_name="change_ticket_status_tool",
            tool_call_id=runtime.tool_call_id,
            arguments={
                "ticket_id": str(ticket_id),
                "new_status": new_status,
            },
            action=action,
        )


TICKET_TOOLS = [
    get_ticket_tool,
    list_tickets_tool,
    create_ticket_tool,
    update_ticket_tool,
    change_ticket_status_tool,
]
