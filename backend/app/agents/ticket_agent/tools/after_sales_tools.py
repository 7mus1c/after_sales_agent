"""售后业务工具：退款、换货、投诉。

写操作全部走第十一章的幂等 + 审批机制：
1. 审批前先创建业务草稿（refund / exchange），审批快照引用草稿 ID 与业务版本；
2. 审批通过后，恢复执行时重新读取业务数据并校验快照，变化则要求重新审批；
3. 审批拒绝 / 超时 / 撤销时同步把草稿与 Workflow 置为取消。
"""

import hashlib
from contextlib import asynccontextmanager
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal
from uuid import UUID, uuid4

from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ticket_agent.approval_gate import run_side_effect_tool
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.tools.ticket_tools import (
    _permission_denied,
    _require_ticket_permission_on,
    _tool_session,
)
from app.models.exchange import Exchange
from app.models.refund import Refund
from app.services import (
    approval_service,
    complaint_service,
    exchange_service,
    order_service,
    refund_service,
)


class CreateRefundInput(BaseModel):
    """创建退款的模型可见参数。"""

    order_id: UUID = Field(description="需要退款的订单 UUID")
    amount: Decimal = Field(gt=0, description="退款金额，必须大于 0")
    reason: str = Field(min_length=1, max_length=1000, description="退款原因")


class GetRefundInput(BaseModel):
    refund_id: UUID = Field(description="退款单 UUID")


class CreateExchangeInput(BaseModel):
    """创建换货的模型可见参数。"""

    order_id: UUID = Field(description="需要换货的订单 UUID")
    sku: str = Field(min_length=1, max_length=64, description="原商品 SKU")
    target_product_id: str = Field(min_length=1, max_length=64, description="目标商品编号")
    target_sku: str = Field(min_length=1, max_length=64, description="目标商品 SKU")
    quantity: int = Field(gt=0, le=100, description="换货数量")
    reason: str = Field(min_length=1, max_length=1000, description="换货原因")


class GetExchangeInput(BaseModel):
    exchange_id: UUID = Field(description="换货单 UUID")


class CreateComplaintInput(BaseModel):
    """创建投诉的模型可见参数。"""

    title: str = Field(min_length=1, max_length=200, description="投诉标题")
    description: str = Field(min_length=1, max_length=5000, description="投诉描述")
    level: Literal["low", "medium", "high", "critical"] = Field(
        default="medium", description="投诉等级"
    )
    order_id: UUID | None = Field(default=None, description="关联订单 UUID，可选")
    ticket_id: UUID | None = Field(default=None, description="关联工单 UUID，可选")


class EscalateComplaintInput(BaseModel):
    """升级投诉的模型可见参数。"""

    complaint_id: UUID = Field(description="投诉 UUID")
    reason: str = Field(min_length=1, max_length=500, description="升级原因")
    new_level: Literal["low", "medium", "high", "critical"] = Field(
        description="升级后的等级，必须高于原等级"
    )


def _money(value: Decimal) -> Decimal:
    """金额统一保留两位小数，避免浮点误差进入数据库。"""

    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _idempotency_key(
    context: TicketAgentContext, tool_call_id: str | None, prefix: str
) -> str:
    """按 Run / attempt / tool_call_id 派生稳定幂等键；同步聊天用随机键。"""

    if context.run_id is None:
        return f"{prefix}:sync:{uuid4().hex}"
    raw = f"{prefix}:{context.run_id}:{context.attempt}:{tool_call_id}"
    return f"{prefix}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:48]}"


@asynccontextmanager
async def _draft_session(context: TicketAgentContext):
    """草稿写入会话：后台 Run 用独立短事务，同步聊天用请求会话。"""

    if context.run_id is not None:
        if context.session_factory is None:
            raise RuntimeError("后台 Run 缺少 session_factory。")
        async with context.session_factory() as db:
            yield db
    else:
        if context.db is None:
            raise RuntimeError("同步聊天缺少请求级 Session。")
        yield context.db


async def _load_approval(
    db: AsyncSession, context: TicketAgentContext, tool_call_id: str | None
) -> tuple[object | None, dict | None]:
    """读取当前工具调用对应的审批单与业务快照。"""

    if context.run_id is None or context.attempt is None or not tool_call_id:
        return None, None
    approval = await approval_service.get_approval_for_tool_call(
        db,
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        attempt=context.attempt,
        tool_call_id=tool_call_id,
    )
    if approval is None:
        return None, None
    payload = approval.payload_snapshot or {}
    return approval, payload.get("business_snapshot")


def _refund_payload(refund) -> dict:
    return {
        "id": str(refund.id),
        "order_id": str(refund.order_id),
        "amount": str(refund.amount),
        "currency": refund.currency,
        "status": refund.status,
        "version": refund.version,
        "approval_id": str(refund.approval_id) if refund.approval_id else None,
        "external_operation_id": (
            str(refund.external_operation_id)
            if refund.external_operation_id
            else None
        ),
        "last_error": refund.last_error,
    }


def _exchange_payload(exchange) -> dict:
    return {
        "id": str(exchange.id),
        "order_id": str(exchange.order_id),
        "original_sku": exchange.original_sku,
        "target_sku": exchange.target_sku,
        "quantity": exchange.quantity,
        "status": exchange.status,
        "version": exchange.version,
        "inventory_reservation_id": (
            str(exchange.inventory_reservation_id)
            if exchange.inventory_reservation_id
            else None
        ),
        "approval_id": (
            str(exchange.approval_id) if exchange.approval_id else None
        ),
    }


@tool(args_schema=CreateRefundInput)
async def create_refund_tool(
    order_id: UUID,
    amount: Decimal,
    reason: str,
    *,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """为订单创建退款申请，金额会校验订单可退额度，高风险操作需要人工审批。"""

    context = runtime.context
    tool_call_id = runtime.tool_call_id
    key = _idempotency_key(context, tool_call_id, "refund")
    money = _money(amount)

    # 1. 审批前创建草稿：审批快照必须引用真实的 refund_id 与业务版本。
    try:
        async with context.db_lock, _draft_session(context) as db:
            await _require_ticket_permission_on(
                db, context, refund_service.CREATE_PERMISSION
            )
            draft = await refund_service.create_refund(
                db,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                order_id=order_id,
                amount=money,
                reason=reason,
                idempotency_key=key,
                require_approval=True,
                commit=True,
            )
            order = await order_service.get_order(
                db,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                order_id=order_id,
            )
            snapshot = refund_service.approval_snapshot(draft, order)
    except PermissionError:
        return _permission_denied()
    except ValueError as exc:
        return {"success": False, "error": str(exc), "error_type": "business_error"}

    refund_id = draft.id

    async def action(db: AsyncSession, arguments: dict, commit: bool) -> dict:
        await _require_ticket_permission_on(
            db, context, refund_service.CREATE_PERMISSION
        )
        approval, saved_snapshot = await _load_approval(db, context, tool_call_id)
        refund = await refund_service.assert_approval_snapshot(
            db, refund_id=refund_id, snapshot=saved_snapshot or snapshot
        )
        if refund.status != "processing":
            refund = await refund_service.mark_processing(
                db, refund, approval_id=approval.id if approval else None
            )
        refund = await refund_service.process_refund(db, refund)
        await db.flush()
        return {"success": True, "refund": _refund_payload(refund)}

    async with context.db_lock:
        output = await run_side_effect_tool(
            context,
            tool_name="create_refund_tool",
            tool_call_id=tool_call_id,
            arguments={
                "order_id": str(order_id),
                "amount": str(money),
                "reason": reason,
            },
            action=action,
            business_snapshot=snapshot,
        )

    if output.get("error_type") == "approval_rejected":
        await _cancel_draft_refund(context, refund_id)
    return output


async def _cancel_draft_refund(
    context: TicketAgentContext, refund_id: UUID
) -> None:
    """审批被拒绝/过期/撤销时同步取消退款草稿与 Workflow。"""

    try:
        async with _draft_session(context) as db:
            refund = await db.get(Refund, refund_id)
            if refund is None:
                return
            await refund_service.cancel(
                db,
                refund,
                code="approval_rejected",
                message="审批未通过，退款已取消",
            )
            await db.commit()
    except Exception:  # pragma: no cover - 取消失败不影响主流程返回
        return


@tool(args_schema=GetRefundInput)
async def get_refund_tool(
    refund_id: UUID,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """查询退款单状态与失败原因。"""

    context = runtime.context
    try:
        async with context.db_lock, _tool_session(context) as db:
            await _require_ticket_permission_on(
                db, context, refund_service.READ_PERMISSION
            )
            refund = await refund_service.get_refund(
                db,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                refund_id=refund_id,
            )
            return {"success": True, "refund": _refund_payload(refund)}
    except PermissionError:
        return _permission_denied()
    except ValueError as exc:
        return {"success": False, "error": str(exc), "error_type": "business_error"}


@tool(args_schema=CreateExchangeInput)
async def create_exchange_tool(
    order_id: UUID,
    sku: str,
    target_product_id: str,
    target_sku: str,
    quantity: int,
    reason: str,
    *,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """为订单创建换货申请，审批通过后幂等预留目标商品库存。"""

    context = runtime.context
    tool_call_id = runtime.tool_call_id
    key = _idempotency_key(context, tool_call_id, "exchange")

    try:
        async with context.db_lock, _draft_session(context) as db:
            await _require_ticket_permission_on(
                db, context, exchange_service.CREATE_PERMISSION
            )
            draft = await exchange_service.create_exchange(
                db,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                order_id=order_id,
                sku=sku,
                target_product_id=target_product_id,
                target_sku=target_sku,
                quantity=quantity,
                reason=reason,
                idempotency_key=key,
                require_approval=True,
                commit=True,
            )
            snapshot = exchange_service.approval_snapshot(draft)
    except PermissionError:
        return _permission_denied()
    except ValueError as exc:
        return {"success": False, "error": str(exc), "error_type": "business_error"}

    exchange_id = draft.id

    async def action(db: AsyncSession, arguments: dict, commit: bool) -> dict:
        await _require_ticket_permission_on(
            db, context, exchange_service.CREATE_PERMISSION
        )
        approval, saved_snapshot = await _load_approval(db, context, tool_call_id)
        exchange = await exchange_service.assert_approval_snapshot(
            db, exchange_id=exchange_id, snapshot=saved_snapshot or snapshot
        )
        exchange = await exchange_service.process_exchange(
            db, exchange, approval_id=approval.id if approval else None
        )
        await db.flush()
        return {"success": True, "exchange": _exchange_payload(exchange)}

    async with context.db_lock:
        output = await run_side_effect_tool(
            context,
            tool_name="create_exchange_tool",
            tool_call_id=tool_call_id,
            arguments={
                "order_id": str(order_id),
                "sku": sku,
                "target_product_id": target_product_id,
                "target_sku": target_sku,
                "quantity": quantity,
                "reason": reason,
            },
            action=action,
            business_snapshot=snapshot,
        )

    if output.get("error_type") == "approval_rejected":
        await _cancel_draft_exchange(context, exchange_id)
    return output


async def _cancel_draft_exchange(
    context: TicketAgentContext, exchange_id: UUID
) -> None:
    """审批被拒绝/过期/撤销时同步取消换货草稿与 Workflow。"""

    try:
        async with _draft_session(context) as db:
            exchange = await db.get(Exchange, exchange_id)
            if exchange is None:
                return
            await exchange_service.cancel(
                db,
                exchange,
                code="approval_rejected",
                message="审批未通过，换货已取消",
            )
            await db.commit()
    except Exception:  # pragma: no cover - 取消失败不影响主流程返回
        return


@tool(args_schema=GetExchangeInput)
async def get_exchange_tool(
    exchange_id: UUID,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """查询换货单状态与库存预留信息。"""

    context = runtime.context
    try:
        async with context.db_lock, _tool_session(context) as db:
            await _require_ticket_permission_on(
                db, context, exchange_service.READ_PERMISSION
            )
            exchange = await exchange_service.get_exchange(
                db,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                exchange_id=exchange_id,
            )
            return {"success": True, "exchange": _exchange_payload(exchange)}
    except PermissionError:
        return _permission_denied()
    except ValueError as exc:
        return {"success": False, "error": str(exc), "error_type": "business_error"}


@tool(args_schema=CreateComplaintInput)
async def create_complaint_tool(
    title: str,
    description: str,
    level: Literal["low", "medium", "high", "critical"] = "medium",
    order_id: UUID | None = None,
    ticket_id: UUID | None = None,
    *,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """创建投诉并记录操作审计，高风险操作需要人工审批。"""

    context = runtime.context

    async def action(db: AsyncSession, arguments: dict, commit: bool) -> dict:
        await _require_ticket_permission_on(
            db, context, complaint_service.CREATE_PERMISSION
        )
        complaint = await complaint_service.create_complaint(
            db,
            tenant_id=context.tenant_id,
            user_id=context.user_id,
            title=title,
            description=description,
            level=level,
            order_id=order_id,
            ticket_id=ticket_id,
            commit=False,
        )
        await db.flush()
        return {
            "success": True,
            "complaint": {
                "id": str(complaint.id),
                "title": complaint.title,
                "level": complaint.level,
                "status": complaint.status,
                "order_id": (
                    str(complaint.order_id) if complaint.order_id else None
                ),
            },
        }

    async with context.db_lock:
        return await run_side_effect_tool(
            context,
            tool_name="create_complaint_tool",
            tool_call_id=runtime.tool_call_id,
            arguments={
                "title": title,
                "description": description,
                "level": level,
                "order_id": str(order_id) if order_id else None,
                "ticket_id": str(ticket_id) if ticket_id else None,
            },
            action=action,
        )


@tool(args_schema=EscalateComplaintInput)
async def escalate_complaint_tool(
    complaint_id: UUID,
    reason: str,
    new_level: Literal["low", "medium", "high", "critical"],
    *,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """升级投诉等级，必须提供升级原因并留下审计记录。"""

    context = runtime.context

    async def action(db: AsyncSession, arguments: dict, commit: bool) -> dict:
        await _require_ticket_permission_on(
            db, context, complaint_service.UPDATE_PERMISSION
        )
        complaint = await complaint_service.escalate_complaint(
            db,
            tenant_id=context.tenant_id,
            complaint_id=complaint_id,
            actor_id=context.user_id,
            reason=reason,
            new_level=new_level,
            commit=False,
        )
        await db.flush()
        return {
            "success": True,
            "complaint": {
                "id": str(complaint.id),
                "level": complaint.level,
                "status": complaint.status,
                "escalation_reason": complaint.escalation_reason,
            },
        }

    async with context.db_lock:
        return await run_side_effect_tool(
            context,
            tool_name="escalate_complaint_tool",
            tool_call_id=runtime.tool_call_id,
            arguments={
                "complaint_id": str(complaint_id),
                "reason": reason,
                "new_level": new_level,
            },
            action=action,
        )


AFTER_SALES_TOOLS = [
    create_refund_tool,
    get_refund_tool,
    create_exchange_tool,
    get_exchange_tool,
    create_complaint_tool,
    escalate_complaint_tool,
]
