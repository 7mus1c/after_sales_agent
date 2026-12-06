"""订单与物流查询工具（只读、无副作用、不触发审批）。"""

from uuid import UUID

from langchain.tools import ToolRuntime, tool
from pydantic import BaseModel, Field

from app.adapters.logistics import LogisticsUnavailable
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.tools.ticket_tools import (
    _permission_denied,
    _require_ticket_permission_on,
    _tool_session,
)
from app.services import order_service


class GetOrderInput(BaseModel):
    """查询订单的模型可见参数。"""

    order_id: UUID = Field(description="需要查询的订单 UUID")


class GetOrderLogisticsInput(BaseModel):
    """查询物流的模型可见参数。"""

    order_id: UUID = Field(description="需要查询物流的订单 UUID")


@tool(args_schema=GetOrderInput)
async def get_order_tool(
    order_id: UUID,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """查询订单详情，返回订单状态、金额与商品明细。"""

    context = runtime.context

    try:
        async with context.db_lock, _tool_session(context) as db:
            await _require_ticket_permission_on(
                db, context, order_service.READ_PERMISSION
            )
            order = await order_service.get_order(
                db,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                order_id=order_id,
            )
            items = await order_service.list_order_items(db, order.id)

            return {
                "success": True,
                "order": {
                    "id": str(order.id),
                    "order_no": order.order_no,
                    "status": order.status,
                    "currency": order.currency,
                    "total_amount": str(order.total_amount),
                    "refunded_amount": str(order.refunded_amount),
                    "items": [
                        {
                            "sku": item.sku,
                            "product_id": item.product_id,
                            "name": item.name,
                            "quantity": item.quantity,
                            "unit_price": str(item.unit_price),
                        }
                        for item in items
                    ],
                },
            }

    except PermissionError:
        return _permission_denied()
    except ValueError as exc:
        return {"success": False, "error": str(exc), "error_type": "business_error"}


@tool(args_schema=GetOrderLogisticsInput)
async def get_order_logistics_tool(
    order_id: UUID,
    runtime: ToolRuntime[TicketAgentContext],
) -> dict:
    """查询订单物流，返回标准化后的物流状态与轨迹。"""

    context = runtime.context

    try:
        async with context.db_lock, _tool_session(context) as db:
            await _require_ticket_permission_on(
                db, context, order_service.READ_PERMISSION
            )
            info = await order_service.query_logistics(
                db,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                order_id=order_id,
            )

            return {
                "success": True,
                "logistics": {
                    "order_id": str(order_id),
                    "order_no": info.order_no,
                    "carrier": info.carrier,
                    "tracking_no": info.tracking_no,
                    "status": info.status,
                    "raw_status": info.raw_status,
                    "status_recognized": info.status_recognized,
                    "events": info.events,
                },
            }

    except PermissionError:
        return _permission_denied()
    except LogisticsUnavailable:
        # 供应商异常不暴露内部报文，只返回稳定错误码。
        return {
            "success": False,
            "error": "物流供应商暂时不可用，请稍后重试",
            "error_type": "provider_unavailable",
        }
    except ValueError as exc:
        return {"success": False, "error": str(exc), "error_type": "business_error"}


ORDER_TOOLS = [get_order_tool, get_order_logistics_tool]
