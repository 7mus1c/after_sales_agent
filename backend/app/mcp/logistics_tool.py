"""Logistics Subagent 使用的 MCP 只读工具与证据账本。

工具本身不实现物流业务规则：它只负责
- 用可信运行时上下文签发服务间令牌；
- 通过 MCP Client 调用独立 MCP Server；
- 记录 Tool 生命周期事件；
- 把成功结果登记到本 Run 的证据账本，供 Supervisor 校验。

账本只存在于当前进程的本次研判中，不写入 Agent State / Checkpoint。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from uuid import UUID, uuid4

from langchain.tools import tool
from pydantic import BaseModel, Field

from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.mcp.client import SERVER_NAME, call_get_order_logistics
from app.mcp.errors import MCPError
from app.models.run_event import RunEventType
from app.services import run_event_service

logger = logging.getLogger(__name__)

TOOL_NAME = "get_order_logistics"
# 单个 Run 最多保留的物流证据数量：只用于研判，不承担历史归档职责。
MAX_LEDGER_ENTRIES = 10


class GetOrderLogisticsInput(BaseModel):
    """模型可见参数：只允许订单 UUID。"""

    order_id: UUID = Field(description="需要查询物流的订单 UUID")


class TriageEvidenceLedger:
    """本次研判的可信证据账本。

    只有 MCP 明确返回 success=true 的结果才登记为可信证据；
    失败结果只记录稳定错误类型。多 Agent 并发写入通过锁串行化，
    字段归属固定：物流证据只由本账本维护，知识库引用由 Context 维护。
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._logistics: dict[str, dict] = {}
        self._failures: dict[str, str] = {}

    async def record_success(self, order_id: UUID, payload: dict) -> None:
        async with self._lock:
            if len(self._logistics) >= MAX_LEDGER_ENTRIES:
                return
            self._logistics[str(order_id)] = payload

    async def record_failure(self, order_id: UUID, error_type: str) -> None:
        async with self._lock:
            self._failures[str(order_id)] = error_type

    def get(self, order_id: str) -> dict | None:
        return self._logistics.get(order_id)

    def order_ids(self) -> tuple[str, ...]:
        return tuple(self._logistics)

    def failures(self) -> dict[str, str]:
        return dict(self._failures)

    def snapshot(self) -> dict[str, dict]:
        return dict(self._logistics)


async def _record_tool_event(
    context: TicketAgentContext,
    tool_id: UUID,
    event_type: RunEventType,
    *,
    success: bool | None = None,
    error_type: str | None = None,
    error: str | None = None,
) -> None:
    """写入 Tool 生命周期事件；统计失败不得中断研判。"""

    if (
        context.run_id is None
        or context.attempt is None
        or context.session_factory is None
    ):
        return
    try:
        async with context.session_factory.begin() as db:
            await run_event_service.record_logical_event(
                db,
                context.run_id,
                event_type=event_type,
                attempt=context.attempt,
                logical_event_key=run_event_service.tool_event_key(
                    context.run_id, context.attempt, tool_id, event_type
                ),
                tool_id=tool_id,
                tool_name=TOOL_NAME,
                success=success,
                error_type=error_type,
                error=error,
                execution_token=context.execution_token,
            )
    except Exception:  # noqa: BLE001 - 事件失败不得改变查询结果
        logger.exception(
            "写入 MCP Tool 事件失败：run_id=%s tool_id=%s", context.run_id, tool_id
        )


def _safe_source(order_id: UUID) -> dict:
    return {"server": SERVER_NAME, "tool": TOOL_NAME, "order_id": str(order_id)}


def _failure_payload(error_type: str, message: str, order_id: UUID) -> dict:
    """回给模型的稳定失败结果：不包含异常、URL、令牌或供应商报文。"""

    return {
        "success": False,
        "error_type": error_type,
        "error": message,
        "source": _safe_source(order_id),
    }


def build_logistics_mcp_tool(
    context: TicketAgentContext,
    ledger: TriageEvidenceLedger,
):
    """构造 Logistics Subagent 唯一可用的业务工具（只读）。"""

    @tool(TOOL_NAME, args_schema=GetOrderLogisticsInput)
    async def get_order_logistics(order_id: UUID) -> dict:
        """查询订单物流状态与轨迹；只读，不会执行退款或换货。"""

        tool_id = uuid4()
        await _record_tool_event(context, tool_id, RunEventType.TOOL_STARTED)

        try:
            payload = await call_get_order_logistics(
                order_id=order_id,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                run_id=context.run_id,
                attempt=context.attempt,
            )
        except MCPError as exc:
            await ledger.record_failure(order_id, exc.error_type)
            await _record_tool_event(
                context,
                tool_id,
                RunEventType.TOOL_FAILED,
                error_type=exc.error_type,
                error=exc.public_message,
            )
            return _failure_payload(exc.error_type, exc.public_message, order_id)
        except Exception:  # noqa: BLE001 - 工具绝不向子 Agent 抛出内部异常
            logger.exception("MCP 物流工具执行异常：order_id=%s", order_id)
            await ledger.record_failure(order_id, "mcp_tool_error")
            await _record_tool_event(
                context,
                tool_id,
                RunEventType.TOOL_FAILED,
                error_type="mcp_tool_error",
                error="物流查询执行异常。",
            )
            return _failure_payload(
                "mcp_tool_error", "物流查询执行异常。", order_id
            )

        success = bool(payload.get("success"))
        if success:
            await ledger.record_success(order_id, payload)
        else:
            await ledger.record_failure(
                order_id, str(payload.get("error_type") or "mcp_tool_error")
            )
        await _record_tool_event(
            context,
            tool_id,
            RunEventType.TOOL_COMPLETED,
            success=success,
        )
        return payload

    return get_order_logistics


def payload_summary(payload: dict) -> dict[str, Any]:
    """从可信 MCP 结果中提取用于交接摘要的最小字段。"""

    logistics = payload.get("logistics") or {}
    return {
        "order_id": logistics.get("order_id"),
        "order_no": logistics.get("order_no"),
        "carrier": logistics.get("carrier"),
        "tracking_no": logistics.get("tracking_no"),
        "status": logistics.get("status"),
        "status_recognized": logistics.get("status_recognized"),
        "event_count": len(logistics.get("events") or []),
    }
