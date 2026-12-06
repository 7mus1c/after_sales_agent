"""有副作用工具的事务内幂等执行。

核心保证：
1. 工具的业务写入与 ToolExecution 成功记录在同一个 PostgreSQL 事务提交；
2. 相同 (run_id, attempt, tool_call_id) 只产生一次副作用；
3. 并发重复调用由唯一约束 + 行锁兜底，不依赖 Python 内存锁；
4. 恢复执行时先校验 RecoveryTask 的 fencing token，旧 Worker 无法写回。
"""

from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tool_execution import ToolExecution, ToolExecutionStatus
from app.services import recovery_task_service

ActionResult = dict
Action = Callable[[AsyncSession, dict, bool], Awaitable[ActionResult]]


class StaleRecoveryLease(RuntimeError):
    """恢复任务租约已失效：当前 Worker 不能继续写入业务结果。"""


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
) -> ActionResult:
    """在调用方事务内执行一次工具，并保证同一 tool_call_id 只产生一次副作用。

    调用方必须用事务上下文（begin）包裹本函数：业务写入、ToolExecution
    记录和状态更新一起提交，任何一步失败都会整体回滚。

    fence 非空时表示这是一次恢复执行：先锁定并校验 RecoveryTask 租约，
    租约失效立即抛 StaleRecoveryLease，不再执行任何业务写入。
    """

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
    await db.flush()
    return output
