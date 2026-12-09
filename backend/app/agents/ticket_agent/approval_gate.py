"""高风险工具的审批闸门：先持久化审批，再调用 LangGraph interrupt。

普通同步聊天（context.run_id 为空）保持原有行为，不进入审批流程。
后台 Run 中，所有有副作用的工具都必须：
1. 先检查 ToolExecution 幂等结果；
2. 创建（或复用）审批单并提交；
3. 调用 interrupt 暂停 Graph；
4. 恢复后重新校验审批状态，只信任审批时保存的参数快照；
5. 在独立短事务里执行副作用并写入 ToolExecution。
"""

import json
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from langgraph.types import interrupt
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.core.config import settings
from app.services import approval_service, audit_service, tool_execution_service
from app.services.approval_service import ApprovalStatus
from app.services.tool_execution_service import ActionResult

logger = logging.getLogger(__name__)

# 需要人工审批的高风险工具：会创建、修改工单或变更业务状态。
HIGH_RISK_TOOLS = frozenset(
    {
        "create_ticket_tool",
        "update_ticket_tool",
        "change_ticket_status_tool",
        "create_refund_tool",
        "create_exchange_tool",
        "create_complaint_tool",
        "escalate_complaint_tool",
    }
)

Action = Callable[[AsyncSession, dict, bool], Awaitable[ActionResult]]

# 等待事件流登记当前 tool_call_id 对应 tool_id 的上限。
# 事件流在同一事件循环内消费，正常会在毫秒级完成；超时只是安全兜底。
TOOL_CALL_BIND_TIMEOUT_SECONDS = 1.0

REJECTION_MESSAGES = {
    ApprovalStatus.REJECTED: "审批未通过，工具未执行。",
    ApprovalStatus.EXPIRED: "审批已过期，工具未执行。",
    ApprovalStatus.CANCELLED: "审批已撤销，工具未执行。",
}


def _json_safe(value):
    """把参数转换为可写入 JSONB 的结构；UUID 等类型统一转成字符串。"""

    return json.loads(json.dumps(value, default=str, ensure_ascii=False))


def _approval_title(tool_name: str) -> str:
    return f"高风险工具待审批：{tool_name}"[:200]


def _approval_description(tool_name: str, arguments: dict) -> str:
    """只展示必要的业务参数摘要，不暴露内部对象或敏感上下文。"""

    summary = json.dumps(arguments, ensure_ascii=False, default=str)
    return f"工具 {tool_name} 请求执行，参数快照：{summary}"[:1000]


def _remember_ticket(context: TicketAgentContext, output: ActionResult) -> None:
    """把工具返回的工单 ID 记入上下文，供 Run 完成时关联 ticket_id。"""

    ticket = output.get("ticket") if isinstance(output, dict) else None
    if isinstance(ticket, dict) and ticket.get("id"):
        try:
            context.ticket_ids.add(UUID(str(ticket["id"])))
        except (TypeError, ValueError):
            logger.warning("工具返回了无法解析的工单 ID，已忽略。")


def _approval_rejected(status: str) -> ActionResult:
    return {
        "success": False,
        "error": REJECTION_MESSAGES.get(status, "审批未通过，工具未执行。"),
        "error_type": "approval_rejected",
    }


async def run_side_effect_tool(
    context: TicketAgentContext,
    *,
    tool_name: str,
    tool_call_id: str | None,
    arguments: dict,
    action: Action,
    business_snapshot: dict | None = None,
) -> ActionResult:
    """执行一个可能有副作用的工具。

    business_snapshot 是可选业务快照（退款单号、金额、业务版本等）；
    传入后会与参数一起写入审批单，恢复执行时用于校验业务数据是否变化。
    """

    # 普通同步聊天：保持原有行为，直接使用请求级 Session。
    if context.run_id is None:
        # 同步聊天没有 Run，但高风险工具的副作用同样要留审计。
        side_effect = tool_name in HIGH_RISK_TOOLS
        try:
            # 有副作用时把 commit 收口到这里：业务写入与审计必须同进同退，
            # 审计写失败时整笔业务操作回滚。
            output = await action(context.db, arguments, not side_effect)
        except PermissionError:
            await context.db.rollback()
            output = tool_execution_service.permission_denied()
        except ValueError as exc:
            await context.db.rollback()
            output = tool_execution_service.business_error(exc)
        if side_effect:
            await audit_service.record_audit(
                context.db,
                tenant_id=context.tenant_id,
                actor_id=context.user_id,
                action=audit_service.TOOL_EXECUTED,
                resource_type="tool_execution",
                result=tool_execution_service.audit_result(output),
                after_snapshot={
                    "tool_name": tool_name,
                    "error_type": output.get("error_type"),
                },
                metadata={"tool_call_id": tool_call_id, "source": "sync_chat"},
            )
            try:
                await context.db.commit()
            except Exception:
                await context.db.rollback()
                raise
        _remember_ticket(context, output)
        return output

    if context.attempt is None or context.session_factory is None:
        raise RuntimeError("后台 Run 必须提供 attempt 和 session_factory。")
    if not tool_call_id:
        raise RuntimeError("后台 Run 的工具调用缺少 tool_call_id，无法保证幂等。")

    run_id = context.run_id
    attempt = context.attempt
    factory = context.session_factory
    arguments_snapshot = _json_safe(arguments)
    snapshot_payload = _json_safe(business_snapshot) if business_snapshot else None

    # 工具终态事件要写进 ToolExecution 的同一个事务。事件流已按
    # metadata.tool_call_id 精确登记了本次调用的 tool_id，这里用同一个
    # tool_call_id 取用；事件流未启动（同步聊天 / 直接调用）时退化为
    # 直接读取，缺失则交由事件流补偿写入。
    if context.event_stream_active:
        claimed_tool_id = await context.wait_tool_call(
            tool_call_id, TOOL_CALL_BIND_TIMEOUT_SECONDS
        )
    else:
        claimed_tool_id = context.claim_tool_call(tool_call_id)
    tool_event = (
        tool_execution_service.ToolEvent(
            run_id=run_id,
            attempt=attempt,
            tool_id=claimed_tool_id,
            tool_name=tool_name,
        )
        if claimed_tool_id is not None
        else None
    )

    # 1. 已经成功执行过：直接回放持久化结果，不再审批、不再产生副作用。
    async with factory() as db:
        existing = await tool_execution_service.get_succeeded_execution(
            db, run_id, attempt, tool_call_id
        )
        if existing is not None and existing.output_snapshot is not None:
            replay = existing.output_snapshot
            _remember_ticket(context, replay)
            return replay

    # 2. 高风险工具：先持久化审批单，再暂停 Graph。
    if settings.AGENT_APPROVAL_ENABLED and tool_name in HIGH_RISK_TOOLS:
        async with factory.begin() as db:
            approval = await approval_service.create_pending_approval(
                db,
                tenant_id=context.tenant_id,
                run_id=run_id,
                attempt=attempt,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                title=_approval_title(tool_name),
                description=_approval_description(tool_name, arguments_snapshot),
                payload_snapshot={
                    "tool_name": tool_name,
                    "arguments": arguments_snapshot,
                    **(
                        {"business_snapshot": snapshot_payload}
                        if snapshot_payload is not None
                        else {}
                    ),
                },
                requested_by=context.user_id,
                execution_token=context.execution_token,
            )
            approval_id = approval.id

        # interrupt 必须发生在审批单提交之后；首次执行在这里暂停。
        interrupt(
            {
                "approval_id": str(approval_id),
                "tool_name": tool_name,
                "title": _approval_title(tool_name),
                "description": _approval_description(tool_name, arguments_snapshot),
                "arguments": arguments_snapshot,
                "business_snapshot": snapshot_payload,
            }
        )

        # 3. 恢复执行：重新验证租户、Run、attempt、tool_call_id 与审批状态。
        async with factory() as db:
            approval = await approval_service.get_approval_for_tool_call(
                db,
                tenant_id=context.tenant_id,
                run_id=run_id,
                attempt=attempt,
                tool_call_id=tool_call_id,
            )
        if (
            approval is None
            or approval.tenant_id != context.tenant_id
            or approval.tool_call_id != tool_call_id
            or approval.tool_name != tool_name
        ):
            raise RuntimeError("审批单与当前工具调用不匹配，拒绝执行。")

        if approval.status != ApprovalStatus.APPROVED:
            return _approval_rejected(approval.status)

        # 只信任审批时保存的参数快照，忽略客户端重新提交的 Tool 参数。
        snapshot = approval.payload_snapshot or {}
        arguments_snapshot = snapshot.get("arguments") or arguments_snapshot

    # 4. 独立短事务执行：业务写入与 ToolExecution 成功记录一起提交。
    async with factory() as db:
        try:
            fence = None
            if context.recovery_task_id is not None:
                if (
                    context.fencing_token is None
                    or context.lease_owner is None
                ):
                    raise RuntimeError("恢复执行缺少 fencing token 或 lease owner。")
                fence = (
                    context.recovery_task_id,
                    context.fencing_token,
                    context.lease_owner,
                )
            execution_fence = (
                (run_id, attempt, context.execution_token)
                if context.execution_token is not None
                else None
            )
            output = await tool_execution_service.execute_once(
                db,
                tenant_id=context.tenant_id,
                run_id=run_id,
                attempt=attempt,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                arguments=arguments_snapshot,
                action=action,
                commit=False,
                fence=fence,
                execution_fence=execution_fence,
                tool_event=tool_event,
                # 只有高风险工具（会改业务状态）需要写统一审计。
                side_effect=tool_name in HIGH_RISK_TOOLS,
                actor_id=context.user_id,
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    _remember_ticket(context, output)
    return output
