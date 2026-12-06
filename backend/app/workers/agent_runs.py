"""独立的 Agent Run Worker，从 PostgreSQL 领取任务并保存执行结果。

第十一章起 Worker 同时负责：
- 普通 Run 执行；
- 识别 LangGraph Interrupt，把 Run 置为 WAITING_APPROVAL；
- 扫描审批过期；
- 领取 RecoveryTask 并从原 Checkpoint 恢复 Graph；
- 租约超时重新认领与 fencing token 防旧 Worker 写回。
"""

import asyncio
import logging
import os
import socket
from uuid import UUID, uuid4

from dotenv import load_dotenv
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.agents.checkpointer import create_checkpointer
from app.agents.ticket_agent.application import extract_agent_response, run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.agents.ticket_agent.model import create_ticket_agent_model
from app.core.config import settings
from app.db.session import AsyncSessionLocal, engine
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.recovery_task import RecoveryTask, RecoveryTaskStatus
from app.models.tool_execution import ToolExecution, ToolExecutionStatus
from app.services import (
    agent_run_service,
    approval_service,
    recovery_task_service,
)
from app.services.permission_service import get_user_permissions
from app.services.user_service import get_active_user

logger = logging.getLogger(__name__)
POLL_INTERVAL = 1

# 每个 Worker 进程一个稳定标识，用于恢复任务租约归属判断。
LEASE_OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"

RECOVERY_ERROR = "Agent 恢复执行失败，请查看服务日志。"


def _build_context(
    run: AgentRun, *, recovery: RecoveryTask | None = None
) -> TicketAgentContext:
    """构造无长事务的运行上下文；工具自己创建独立短事务。"""

    return TicketAgentContext(
        tenant_id=run.tenant_id,
        user_id=run.user_id,
        run_id=run.id,
        attempt=run.attempt,
        session_factory=AsyncSessionLocal,
        recovery_task_id=recovery.id if recovery is not None else None,
        fencing_token=recovery.fencing_token if recovery is not None else None,
        lease_owner=LEASE_OWNER if recovery is not None else None,
    )


async def _check_executor(run: AgentRun) -> str | None:
    """检查发起人和权限，返回错误文案或 None。"""

    async with AsyncSessionLocal() as db:
        user = await get_active_user(db, run.user_id, run.tenant_id)
        if user is None:
            return "发起人或所属租户已停用。"
        permissions = await get_user_permissions(db, run.user_id, run.tenant_id)
        if agent_run_service.RUN_PERMISSION not in permissions:
            return "发起人无权执行 Agent Run。"
    return None


def _ticket_id(context: TicketAgentContext) -> UUID | None:
    return next(iter(context.ticket_ids)) if len(context.ticket_ids) == 1 else None


async def _execute_attempt(graph, run: AgentRun) -> str | None:
    """执行一次已领取的任务，返回需要记录的错误；None 表示已处理完成。"""

    permission_error = await _check_executor(run)
    if permission_error is not None:
        return permission_error

    context = _build_context(run)
    state = await run_ticket_agent(
        graph,
        run.message,
        context,
        run_id=run.id,
        attempt=run.attempt,
        event_session_factory=AsyncSessionLocal,
        thread_id=agent_run_service.langgraph_thread_id(run),
    )

    # 审批暂停不是失败：写入 WAITING_APPROVAL，等待人工决策。
    if state.get("__interrupt__"):
        async with AsyncSessionLocal.begin() as db:
            paused = await agent_run_service.pause_run(db, run)
        if paused:
            logger.info(
                "Agent Run %s attempt %s waiting for approval", run.id, run.attempt
            )
        return None

    if state["task_status"] != "completed":
        return state["error"] or "Agent 执行失败。"

    async with AsyncSessionLocal.begin() as db:
        completed = await agent_run_service.complete_run(
            db,
            run,
            result=extract_agent_response(state["messages"]),
            ticket_id=_ticket_id(context),
        )
    if completed:
        logger.info("Agent Run %s attempt %s completed", run.id, run.attempt)
    return None


async def execute_run(graph, run: AgentRun, timeout_seconds: int) -> None:
    """执行并监控一次尝试，负责响应取消、限制执行时间和记录失败。"""

    task = asyncio.create_task(_execute_attempt(graph, run))
    try:
        async with asyncio.timeout(timeout_seconds):
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=POLL_INTERVAL)
                if not done:
                    # 监控用自己的会话，执行中的 Agent 不共享这个连接。
                    async with AsyncSessionLocal() as db:
                        if not await agent_run_service.is_running(db, run):
                            return
            error = task.result()
    except TimeoutError:
        error = agent_run_service.TIMEOUT_ERROR
    except Exception:
        logger.exception("Agent Run %s attempt %s failed", run.id, run.attempt)
        error = "Agent 执行失败，请查看服务日志。"
    finally:
        if not task.done():
            task.cancel()
        # 等执行协程退出并释放资源后，再用单独的事务记录失败。
        await asyncio.gather(task, return_exceptions=True)

    if error is not None:
        async with AsyncSessionLocal.begin() as db:
            failed = await agent_run_service.fail_run(db, run, error)
        if failed:
            logger.info("Agent Run %s attempt %s failed", run.id, run.attempt)


async def _load_recovery_context(
    task: RecoveryTask,
) -> tuple[AgentRun | None, Approval | None]:
    async with AsyncSessionLocal() as db:
        run = await db.get(AgentRun, task.run_id)
        approval = await db.get(Approval, task.approval_id)
    return run, approval


def _resume_value(approval: Approval) -> dict:
    return {
        "approval_id": str(approval.id),
        "decision": approval.decision,
    }


async def _mark_recovery_completed(
    task: RecoveryTask, *, fencing_token: int
) -> None:
    async with AsyncSessionLocal.begin() as db:
        await recovery_task_service.complete_task(
            db, task, fencing_token=fencing_token, lease_owner=LEASE_OWNER
        )


async def _fail_recovery(
    task: RecoveryTask,
    run: AgentRun,
    error: str,
    *,
    fencing_token: int,
    retry_delay_seconds: int,
) -> None:
    """记录恢复失败：未达上限回到队列，达到上限时同时终止 Run。"""

    async with AsyncSessionLocal.begin() as db:
        status = await recovery_task_service.fail_task(
            db,
            task,
            fencing_token=fencing_token,
            lease_owner=LEASE_OWNER,
            error=error,
            max_attempts=settings.AGENT_RECOVERY_MAX_ATTEMPTS,
            retry_delay_seconds=retry_delay_seconds,
        )
        if status is None:
            return
        if status == RecoveryTaskStatus.FAILED:
            await agent_run_service.fail_run(
                db,
                run,
                error,
                allowed_status=AgentRunStatus.WAITING_APPROVAL,
            )
            logger.info("Recovery task %s permanently failed", task.id)


async def _ticket_id_from_executions(run_id: UUID, attempt: int) -> UUID | None:
    """从已成功的 ToolExecution 输出中恢复唯一工单 ID。

    Checkpoint 收尾时不会再执行工具，ticket_id 只能从持久化的工具输出里取。
    只有一个唯一 ID 时才写回 Run；多个不同 ID 说明本次执行触及了多张工单，
    保持既有语义（ticket_id 为空）并记录告警，不能随意取第一条。
    """

    async with AsyncSessionLocal() as db:
        outputs = (
            await db.scalars(
                select(ToolExecution.output_snapshot).where(
                    ToolExecution.run_id == run_id,
                    ToolExecution.attempt == attempt,
                    ToolExecution.status == ToolExecutionStatus.SUCCEEDED,
                )
            )
        ).all()

    ticket_ids: set[UUID] = set()
    for output in outputs:
        ticket = output.get("ticket") if isinstance(output, dict) else None
        if not isinstance(ticket, dict) or not ticket.get("id"):
            continue
        try:
            ticket_ids.add(UUID(str(ticket["id"])))
        except (TypeError, ValueError):
            continue

    if len(ticket_ids) == 1:
        return next(iter(ticket_ids))
    if len(ticket_ids) > 1:
        logger.warning(
            "Run %s attempt %s 关联多个工单，ticket_id 保持为空：%s",
            run_id,
            attempt,
            sorted(str(ticket_id) for ticket_id in ticket_ids),
        )
    return None


async def _finalize_from_checkpoint(
    task: RecoveryTask, run: AgentRun, values: dict, *, fencing_token: int
) -> None:
    """Graph 已完成但 Run 尚未收尾：直接用 Checkpoint 的最终状态完成 Run。"""

    messages = values.get("messages") or []
    result = extract_agent_response(messages)
    task_status = values.get("task_status")
    if task_status != "completed":
        await _fail_recovery(
            task,
            run,
            values.get("error") or "Agent 执行失败。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
        )
        return

    # 不重新执行 Graph / Tool：从已提交的成功执行记录中恢复工单 ID。
    ticket_id = await _ticket_id_from_executions(run.id, run.attempt)

    async with AsyncSessionLocal.begin() as db:
        if not await recovery_task_service.assert_fence(
            db, task.id, fencing_token, LEASE_OWNER
        ):
            return
        await agent_run_service.complete_run(
            db,
            run,
            result=result,
            ticket_id=ticket_id,
            allowed_status=AgentRunStatus.WAITING_APPROVAL,
        )
        await recovery_task_service.complete_task(
            db, task, fencing_token=fencing_token, lease_owner=LEASE_OWNER
        )


async def recover_task(graph, task: RecoveryTask, timeout_seconds: int) -> None:
    """验证审批与 Checkpoint 后恢复原 Graph。

    RecoverTask 已经被认领，fencing_token 是本次认领的令牌；
    旧 Worker 的令牌在重新认领后会失效，无法写回结果。
    """

    fencing_token = task.fencing_token
    run, approval = await _load_recovery_context(task)

    if run is None or approval is None:
        await _mark_recovery_completed(task, fencing_token=fencing_token)
        return
    if run.status != AgentRunStatus.WAITING_APPROVAL:
        # Run 已被取消/完成或已进入其他状态：任务不再有效。
        await _mark_recovery_completed(task, fencing_token=fencing_token)
        return
    if run.attempt != task.attempt or approval.attempt != task.attempt:
        await _fail_recovery(
            task,
            run,
            "审批、Run 与恢复任务的 attempt 不一致。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
        )
        return
    if approval.tenant_id != run.tenant_id or approval.run_id != run.id:
        await _fail_recovery(
            task,
            run,
            "审批单与 Run 的租户或关联关系不一致。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
        )
        return
    if approval.status not in (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED):
        await _fail_recovery(
            task,
            run,
            "审批状态不允许恢复执行。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
        )
        return

    config = {
        "configurable": {
            "thread_id": agent_run_service.langgraph_thread_id(run),
        }
    }
    snapshot = await graph.aget_state(config)
    if not snapshot.values and not snapshot.interrupts:
        await _fail_recovery(
            task,
            run,
            "没有可用的 Checkpoint，无法恢复。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
        )
        return

    if snapshot.interrupts:
        matching = [
            item
            for item in snapshot.interrupts
            if isinstance(item.value, dict)
            and str(item.value.get("approval_id")) == str(approval.id)
        ]
        if not matching:
            await _fail_recovery(
                task,
                run,
                "Checkpoint 的中断位置与审批单不匹配。",
                fencing_token=fencing_token,
                retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            )
            return
        resume = _resume_value(approval)
        continue_from_checkpoint = False
    elif not snapshot.next:
        # Graph 已经执行完成，只是 Run 没来得及收尾：不再执行 Graph。
        await _finalize_from_checkpoint(
            task, run, snapshot.values, fencing_token=fencing_token
        )
        return
    else:
        # 中断已经被上次恢复消费，但后续节点失败：从最后一个 Checkpoint
        # 继续执行（输入为 None），而不是重新跑一个新 Run。
        resume = None
        continue_from_checkpoint = True

    context = _build_context(run, recovery=task)
    try:
        state = await asyncio.wait_for(
            run_ticket_agent(
                graph,
                run.message,
                context,
                run_id=run.id,
                attempt=run.attempt,
                event_session_factory=AsyncSessionLocal,
                thread_id=agent_run_service.langgraph_thread_id(run),
                resume=resume,
                continue_from_checkpoint=continue_from_checkpoint,
            ),
            timeout_seconds,
        )
    except TimeoutError:
        await _fail_recovery(
            task,
            run,
            agent_run_service.TIMEOUT_ERROR,
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
        )
        return
    except Exception:
        logger.exception("Recovery task %s failed", task.id)
        await _fail_recovery(
            task,
            run,
            RECOVERY_ERROR,
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
        )
        return

    # 恢复过程中又触发了下一条审批：Run 保持 WAITING_APPROVAL，本任务完成。
    if state.get("__interrupt__"):
        await _mark_recovery_completed(task, fencing_token=fencing_token)
        return

    if state["task_status"] != "completed":
        await _fail_recovery(
            task,
            run,
            state["error"] or "Agent 执行失败。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
        )
        return

    # 工具的业务写入已经在工具自己的短事务里提交；这里只写 Run 结果与任务状态。
    async with AsyncSessionLocal.begin() as db:
        if not await recovery_task_service.assert_fence(
            db, task.id, fencing_token, LEASE_OWNER
        ):
            logger.warning("恢复任务 %s 租约已失效，放弃写回结果。", task.id)
            return
        await agent_run_service.complete_run(
            db,
            run,
            result=extract_agent_response(state["messages"]),
            ticket_id=_ticket_id(context),
            allowed_status=AgentRunStatus.WAITING_APPROVAL,
        )
        await recovery_task_service.complete_task(
            db, task, fencing_token=fencing_token, lease_owner=LEASE_OWNER
        )
    logger.info("Recovery task %s completed", task.id)


async def serve() -> None:
    """初始化 Checkpointer 和图，循环处理过期、恢复任务与新 Run。"""

    resources = await create_checkpointer()
    graph = build_ticket_agent_graph(
        create_ticket_agent_model(), checkpointer=resources.saver
    )
    timeout_seconds = settings.AGENT_RUN_TIMEOUT_SECONDS
    lease_seconds = settings.AGENT_RECOVERY_LEASE_SECONDS
    logger.info("Agent Run Worker started (%s)", LEASE_OWNER)
    try:
        while True:
            try:
                async with AsyncSessionLocal.begin() as db:
                    await agent_run_service.expire_runs(db)
                    await approval_service.expire_approvals(db)
                    task = await recovery_task_service.claim_next_task(
                        db, lease_owner=LEASE_OWNER, lease_seconds=lease_seconds
                    )
                    # 同一轮只领取一种工作，避免恢复任务和新 Run 互相争用连接。
                    run = (
                        None
                        if task is not None
                        else await agent_run_service.claim_next_run(
                            db, timeout_seconds
                        )
                    )
                if task is not None:
                    logger.info(
                        "Recovery task %s attempt %s claimed", task.id, task.attempts
                    )
                    await recover_task(graph, task, timeout_seconds)
                    continue
                if run is not None:
                    logger.info(
                        "Agent Run %s attempt %s running", run.id, run.attempt
                    )
                    await execute_run(graph, run, timeout_seconds)
                    continue
            except SQLAlchemyError:
                logger.exception("Agent Run Worker database operation failed")
            await asyncio.sleep(POLL_INTERVAL)
    finally:
        await resources.aclose()
        await engine.dispose()


if __name__ == "__main__":
    load_dotenv()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    engine.echo = False
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
