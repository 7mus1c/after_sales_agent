"""有副作用工具的事务内幂等执行。

核心保证：
1. 工具的业务写入与 ToolExecution 成功记录在同一个 PostgreSQL 事务提交；
2. 相同 (run_id, attempt, tool_call_id) 只产生一次副作用；
3. 并发重复调用由唯一约束 + 行锁兜底，不依赖 Python 内存锁；
4. 恢复执行时先校验 RecoveryTask 的 fencing token，旧 Worker 无法写回。
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditResult
from app.models.run_event import RunEventType
from app.models.tool_execution import ToolExecution, ToolExecutionStatus
from app.services import (
    audit_service,
    outbox_service,
    recovery_task_service,
    run_event_service,
)

ActionResult = dict
Action = Callable[[AsyncSession, dict, bool], Awaitable[ActionResult]]

RUN_EVENT_AGGREGATE = "agent_run"


@dataclass(frozen=True)
class ToolEvent:
    """Tool 终态事件在业务事务内写 RunEvent / Outbox 所需的最小信息。"""

    run_id: UUID
    attempt: int
    tool_id: UUID
    tool_name: str


def tool_event_key(event: ToolEvent, event_type: RunEventType) -> str:
    """Tool 生命周期事件的稳定逻辑键（与事件流消费方保持一致）。"""

    return (
        f"tool:{event.run_id}:{event.attempt}:{event.tool_id}:{event_type.value}"
    )


async def _record_tool_outcome(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    event: ToolEvent,
    success: bool,
    execution_token: int | None = None,
) -> None:
    """在业务事务内写入 Tool 终态事件与 Outbox。

    业务写入、ToolExecution、RunEvent 与 Outbox 同进同退：
    ToolExecution 提交成功就一定能在时间线上看到该事件，Worker 崩溃后
    也能由 Outbox Worker 补投。
    """

    event_type = RunEventType.TOOL_COMPLETED
    logical_key = tool_event_key(event, event_type)
    payload = {
        "target": "run_event",
        "run_id": str(event.run_id),
        "attempt": event.attempt,
        "event_type": event_type.value,
        "tool_id": str(event.tool_id),
        "tool_name": event.tool_name,
        "success": success,
    }
    await outbox_service.enqueue(
        db,
        tenant_id=tenant_id,
        aggregate_type=RUN_EVENT_AGGREGATE,
        aggregate_id=event.run_id,
        event_type="run.tool_completed",
        logical_key=logical_key,
        payload=payload,
    )
    await run_event_service.record_logical_event(
        db,
        event.run_id,
        event_type=event_type,
        attempt=event.attempt,
        logical_event_key=logical_key,
        tool_id=event.tool_id,
        tool_name=event.tool_name,
        success=success,
        execution_token=execution_token,
    )


class StaleRecoveryLease(RuntimeError):
    """恢复任务租约已失效：当前 Worker 不能继续写入业务结果。"""


class StaleExecutionLease(RuntimeError):
    """Run 执行权令牌已失效：旧 Worker 不能继续写入任何业务副作用。"""


def business_error(exc: ValueError) -> ActionResult:
    return {
        "success": False,
        "error": str(exc),
        "error_type": "business_error",
    }


def permission_denied() -> ActionResult:
    return {
        "success": False,
        "error": "你没有权限执行此工单操作",
        "error_type": "permission_denied",
    }


def audit_result(output: dict) -> str:
    """把工具结果映射成审计结果：成功、业务失败、权限拒绝。"""

    if output.get("success") is True:
        return AuditResult.SUCCESS
    if output.get("error_type") == "permission_denied":
        return AuditResult.DENIED
    return AuditResult.FAILURE


async def get_succeeded_execution(
    db: AsyncSession, run_id: UUID, attempt: int, tool_call_id: str
) -> ToolExecution | None:
    """读取已经成功的执行记录，供恢复时直接回放结果。"""

    return await db.scalar(
        select(ToolExecution).where(
            ToolExecution.run_id == run_id,
            ToolExecution.attempt == attempt,
            ToolExecution.tool_call_id == tool_call_id,
            ToolExecution.status == ToolExecutionStatus.SUCCEEDED,
        )
    )


async def execute_once(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    run_id: UUID,
    attempt: int,
    tool_call_id: str,
    tool_name: str,
    arguments: dict,
    action: Action,
    commit: bool = False,
    fence: tuple[UUID, int, str] | None = None,
    execution_fence: tuple[UUID, int, int] | None = None,
    tool_event: ToolEvent | None = None,
    side_effect: bool = False,
    actor_id: UUID | None = None,
) -> ActionResult:
    """在调用方事务内执行一次工具，并保证同一 tool_call_id 只产生一次副作用。

    调用方必须用事务上下文（begin）包裹本函数：业务写入、ToolExecution
    记录和状态更新一起提交，任何一步失败都会整体回滚。

    side_effect=True 时，本次调用会额外写入一条统一审计（tool.executed），
    审计与副作用同事务：审计写不进去，本次工具执行也不会成功。

    锁顺序固定为 AgentRun → RecoveryTask → ToolExecution → 业务行：
    1. execution_fence 非空时先锁 AgentRun 并校验执行权令牌，旧 Worker
       在 Run 被接管后无法再写任何业务副作用；
    2. fence 非空时再锁定并校验 RecoveryTask 租约，租约失效抛
       StaleRecoveryLease；
    3. 最后才读写 ToolExecution 与业务表，避免与完成/取消事务形成环。
    """

    if execution_fence is not None:
        fence_run_id, fence_attempt, fence_token = execution_fence
        locked = await run_event_service.lock_writable_run(
            db, fence_run_id, fence_attempt, fence_token
        )
        if locked is None:
            raise StaleExecutionLease("Run 执行权已失效，拒绝写回业务结果。")
    elif tool_event is not None:
        # 没有执行权令牌时退回原有行为：只锁 AgentRun 做状态/attempt 守卫。
        await run_event_service.lock_writable_run(
            db, tool_event.run_id, tool_event.attempt
        )

    if fence is not None:
        if not await recovery_task_service.assert_fence(db, *fence):
            raise StaleRecoveryLease("恢复任务租约已失效，拒绝写回业务结果。")

    row = await db.scalar(
        select(ToolExecution)
        .where(
            ToolExecution.run_id == run_id,
            ToolExecution.attempt == attempt,
            ToolExecution.tool_call_id == tool_call_id,
        )
        .with_for_update()
    )

    if row is None:
        inserted_id = await db.scalar(
            insert(ToolExecution)
            .values(
                tenant_id=tenant_id,
                run_id=run_id,
                attempt=attempt,
                tool_call_id=tool_call_id,
                # 事件流按 tool_call_id 登记了本次工具 Runnable 的 run_id：
                # 写入后，轨迹控制台可以按 tool_id 精确关联时间线与快照。
                tool_id=tool_event.tool_id if tool_event is not None else None,
                tool_name=tool_name,
                status=ToolExecutionStatus.RUNNING,
                input_snapshot=arguments,
            )
            .on_conflict_do_nothing(
                constraint="uq_tool_executions_run_attempt_tool_call"
            )
            .returning(ToolExecution.id)
        )
        if inserted_id is None:
            # 另一个并发事务先插入了同一 tool_call_id；等它提交后再读结果。
            row = await db.scalar(
                select(ToolExecution)
                .where(
                    ToolExecution.run_id == run_id,
                    ToolExecution.attempt == attempt,
                    ToolExecution.tool_call_id == tool_call_id,
                )
                .with_for_update()
            )
        else:
            row = await db.get(ToolExecution, inserted_id)

    if row is None:
        raise RuntimeError("ToolExecution 记录未能创建。")

    # 之前没登记到 tool_id（例如事件流登记超时）时，这里补写一次；
    # 已有值不覆盖，避免并发工具串线。
    if row.tool_id is None and tool_event is not None:
        row.tool_id = tool_event.tool_id
        await db.flush()

    if row.status == ToolExecutionStatus.SUCCEEDED and row.output_snapshot is not None:
        # 已经成功执行过：直接返回持久化结果，不重复产生副作用。
        return row.output_snapshot

    try:
        output = await action(db, arguments, commit)
    except PermissionError:
        output = permission_denied()
    except ValueError as exc:
        output = business_error(exc)

    now = await db.scalar(select(func.clock_timestamp()))
    if output.get("success") is True:
        row.status = ToolExecutionStatus.SUCCEEDED
        row.output_snapshot = output
    else:
        row.status = ToolExecutionStatus.FAILED
        row.output_snapshot = output
    row.finished_at = now
    if side_effect:
        # 只记录工具名、状态与错误类型，不落模型输入或原始工具参数；
        # 审计与副作用同事务，写失败会连带回滚本次业务写入。
        await audit_service.record_audit(
            db,
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=audit_service.TOOL_EXECUTED,
            resource_type="tool_execution",
            resource_id=row.id,
            run_id=run_id,
            result=audit_result(output),
            after_snapshot={
                "tool_name": tool_name,
                "status": row.status,
                "error_type": output.get("error_type"),
            },
            metadata={"attempt": attempt, "tool_call_id": tool_call_id},
        )
    await db.flush()

    if tool_event is not None:
        await _record_tool_outcome(
            db,
            tenant_id=tenant_id,
            event=tool_event,
            success=output.get("success") is True,
            execution_token=(
                execution_fence[2] if execution_fence is not None else None
            ),
        )
    return output
