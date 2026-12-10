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
import time
from contextlib import suppress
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
from app.core.tracing import configure_langsmith_tracing
from app.db.session import AsyncSessionLocal, engine
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalStatus
from app.models.recovery_task import (
    RecoveryTask,
    RecoveryTaskKind,
    RecoveryTaskStatus,
)
from app.models.tool_execution import ToolExecution, ToolExecutionStatus
from app.observability import (
    bind_run_context,
    run_span,
    setup_worker_observability,
    shutdown_observability,
    span,
)
from app.observability.health import dependency_probe_loop, stop_metrics_server
from app.observability.heartbeat import HeartbeatLoop
from app.observability.metrics import (
    AGENT_APPROVALS_WAITING,
    WORKER_IN_PROGRESS,
    WORKER_LEASE_EXPIRED,
    WORKER_RECOVERY_TASKS,
    WORKER_RUNS_CLAIMED,
    WORKER_RUNS_COMPLETED,
    WORKER_RUNS_FAILED,
    WORKER_RUNS_RECOVERED,
    record_worker_run_duration,
)
from app.services import (
    agent_run_service,
    approval_service,
    recovery_task_service,
    run_event_service,
)
from app.services.permission_service import get_user_permissions
from app.services.user_service import get_active_user
from app.workers.lifecycle import DrainOutcome, GracefulShutdown

logger = logging.getLogger(__name__)
POLL_INTERVAL = 1

# 每个 Worker 进程一个稳定标识，用于恢复任务租约归属判断。
LEASE_OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"

RECOVERY_ERROR = "Agent 恢复执行失败，请查看服务日志。"


def _build_context(
    run: AgentRun,
    *,
    recovery: RecoveryTask | None = None,
    session_factory=None,
) -> TicketAgentContext:
    """构造无长事务的运行上下文；工具自己创建独立短事务。

    ``session_factory`` 可注入：评估链路会把 Worker 的会话指向测试/评估库，
    不再通过替换模块全局变量实现。
    """

    return TicketAgentContext(
        tenant_id=run.tenant_id,
        user_id=run.user_id,
        run_id=run.id,
        attempt=run.attempt,
        session_factory=session_factory or AsyncSessionLocal,
        execution_token=run.execution_token,
        recovery_task_id=recovery.id if recovery is not None else None,
        fencing_token=recovery.fencing_token if recovery is not None else None,
        lease_owner=LEASE_OWNER if recovery is not None else None,
    )


async def _check_executor(run: AgentRun, *, session_factory=None) -> str | None:
    """检查发起人和权限，返回错误文案或 None。"""

    factory = session_factory or AsyncSessionLocal
    async with factory() as db:
        user = await get_active_user(db, run.user_id, run.tenant_id)
        if user is None:
            return "发起人或所属租户已停用。"
        permissions = await get_user_permissions(db, run.user_id, run.tenant_id)
        if agent_run_service.RUN_PERMISSION not in permissions:
            return "发起人无权执行 Agent Run。"
    return None


def _ticket_id(context: TicketAgentContext) -> UUID | None:
    return next(iter(context.ticket_ids)) if len(context.ticket_ids) == 1 else None


def _interrupt_approval_id(state: dict) -> str | None:
    """从 interrupt 负载中提取审批 ID，只用于 Trace 属性，不影响控制流。"""

    interrupts = state.get("__interrupt__") or []
    try:
        for item in interrupts:
            value = getattr(item, "value", None) or item
            if isinstance(value, dict) and value.get("approval_id"):
                return str(value["approval_id"])
    except Exception:  # noqa: BLE001 - 观测属性解析失败不得影响业务
        return None
    return None


async def _execute_attempt(
    graph, run: AgentRun, *, session_factory=None
) -> str | None:
    """执行一次已领取的任务，返回需要记录的错误；None 表示已处理完成。"""

    factory = session_factory or AsyncSessionLocal
    permission_error = await _check_executor(run, session_factory=factory)
    if permission_error is not None:
        return permission_error

    context = _build_context(run, session_factory=factory)
    state = await run_ticket_agent(
        graph,
        run.message,
        context,
        run_id=run.id,
        attempt=run.attempt,
        event_session_factory=factory,
        thread_id=agent_run_service.langgraph_thread_id(run),
    )

    # 审批暂停不是失败：写入 WAITING_APPROVAL，等待人工决策。
    if state.get("__interrupt__"):
        with span(
            "run.pause",
            attributes={
                "run_id": str(run.id),
                "tenant_id": str(run.tenant_id),
                "attempt": run.attempt,
                "approval_id": _interrupt_approval_id(state),
            },
        ):
            async with factory.begin() as db:
                paused = await agent_run_service.pause_run(
                    db, run, execution_token=run.execution_token
                )
        if paused:
            logger.info(
                "Agent Run %s attempt %s waiting for approval", run.id, run.attempt
            )
        return None

    if state["task_status"] != "completed":
        return state["error"] or "Agent 执行失败。"

    with span(
        "run.complete",
        attributes={
            "run_id": str(run.id),
            "tenant_id": str(run.tenant_id),
            "attempt": run.attempt,
        },
    ) as complete_span:
        async with factory.begin() as db:
            completed = await agent_run_service.complete_run(
                db,
                run,
                result=extract_agent_response(state["messages"]),
                ticket_id=_ticket_id(context),
                execution_token=run.execution_token,
            )
        if completed and complete_span is not None:
            ticket = _ticket_id(context)
            if ticket is not None:
                complete_span.set_attribute("run.ticket_id", str(ticket))
    if completed:
        WORKER_RUNS_COMPLETED.inc()
        logger.info("Agent Run %s attempt %s completed", run.id, run.attempt)
    return None


async def execute_run(
    graph,
    run: AgentRun,
    timeout_seconds: int,
    *,
    session_factory=None,
    poll_interval: float | None = None,
) -> None:
    """执行并监控一次尝试，负责响应取消、限制执行时间和记录失败。

    ``session_factory`` / ``poll_interval`` 可注入：评估链路不再替换本模块的
    全局变量，避免并发业务请求被评估配置污染。

    观测接入只增加 Span 与指标：执行权令牌、attempt、租约与状态流转语义
    完全不变；Trace 上下文来自创建 Run 时持久化的 traceparent。
    """

    factory = session_factory or AsyncSessionLocal
    interval = POLL_INTERVAL if poll_interval is None else poll_interval
    started_at = time.perf_counter()

    WORKER_IN_PROGRESS.inc()
    try:
        # 以持久化的父上下文开启执行 Span：同一 Run 从 API 提交到 Worker
        # 执行共享 trace_id；上下文缺失时退化为独立 Trace，不影响业务。
        with run_span(
            "run.execute",
            run,
            attributes={
                "agent.component": "worker",
                "run.status": str(run.status),
            },
        ):
            with bind_run_context(run.id, run.tenant_id, run.attempt):
                await _execute_with_monitoring(
                    graph, run, timeout_seconds, factory, interval
                )
    finally:
        WORKER_IN_PROGRESS.dec()
        record_worker_run_duration(time.perf_counter() - started_at)


async def _execute_with_monitoring(
    graph, run: AgentRun, timeout_seconds: int, factory, interval: float
) -> None:
    """原有执行与超时/取消监控逻辑，不改变任何状态语义。"""

    task = asyncio.create_task(
        _execute_attempt(graph, run, session_factory=factory)
    )
    try:
        async with asyncio.timeout(timeout_seconds):
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=interval)
                if not done:
                    # 监控用自己的会话，执行中的 Agent 不共享这个连接。
                    async with factory() as db:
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
        with span(
            "run.fail",
            attributes={
                "run_id": str(run.id),
                "tenant_id": str(run.tenant_id),
                "attempt": run.attempt,
                "agent.outcome": "failed",
            },
        ):
            async with factory.begin() as db:
                failed = await agent_run_service.fail_run(
                    db, run, error, execution_token=run.execution_token
                )
        if failed:
            WORKER_RUNS_FAILED.inc()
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
    WORKER_RECOVERY_TASKS.labels(kind=str(task.kind), outcome="completed").inc()


async def _fail_recovery(
    task: RecoveryTask,
    run: AgentRun,
    error: str,
    *,
    fencing_token: int,
    retry_delay_seconds: int,
    allowed_status: AgentRunStatus = AgentRunStatus.WAITING_APPROVAL,
    execution_token: int | None = None,
    permanent: bool = False,
) -> None:
    """记录恢复失败：未达上限回到队列，达到上限（或不可重试）时终止 Run。

    permanent=True 表示无法通过重试修复（Checkpoint 缺失/读取失败、
    审批已终止等），此时直接结束任务和 Run，避免静默从头执行。
    """

    async with AsyncSessionLocal.begin() as db:
        # 固定锁顺序 AgentRun → RecoveryTask：先锁 Run 并校验执行权，
        # 再校验任务租约，避免与工具事务的加锁顺序形成环。
        locked = await run_event_service.lock_writable_run(
            db, run.id, run.attempt, execution_token=execution_token
        )
        if locked is None:
            # Run 已被取消/接管：不再修改任务，交给取消逻辑或租约过期处理。
            return
        status = await recovery_task_service.fail_task(
            db,
            task,
            fencing_token=fencing_token,
            lease_owner=LEASE_OWNER,
            error=error,
            max_attempts=settings.AGENT_RECOVERY_MAX_ATTEMPTS,
            retry_delay_seconds=retry_delay_seconds,
            permanent=permanent,
        )
        if status is None:
            return
        if status == RecoveryTaskStatus.FAILED:
            await agent_run_service.fail_run(
                db,
                run,
                error,
                allowed_status=allowed_status,
                execution_token=execution_token,
            )
            logger.info("Recovery task %s permanently failed", task.id)
            WORKER_RECOVERY_TASKS.labels(
                kind=str(task.kind), outcome="failed"
            ).inc()
        else:
            WORKER_RECOVERY_TASKS.labels(kind=str(task.kind), outcome="retry").inc()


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
    task: RecoveryTask,
    run: AgentRun,
    values: dict,
    *,
    fencing_token: int,
    allowed_status: AgentRunStatus = AgentRunStatus.WAITING_APPROVAL,
    execution_token: int | None = None,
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
            allowed_status=allowed_status,
            execution_token=execution_token,
        )
        return

    # 不重新执行 Graph / Tool：从已提交的成功执行记录中恢复工单 ID。
    ticket_id = await _ticket_id_from_executions(run.id, run.attempt)

    async with AsyncSessionLocal.begin() as db:
        # AgentRun → RecoveryTask 固定锁顺序，先校验执行权再校验租约。
        locked = await run_event_service.lock_writable_run(
            db, run.id, run.attempt, execution_token=execution_token
        )
        if locked is None:
            return
        if not await recovery_task_service.assert_fence(
            db, task.id, fencing_token, LEASE_OWNER
        ):
            return
        await agent_run_service.complete_run(
            db,
            run,
            result=result,
            ticket_id=ticket_id,
            allowed_status=allowed_status,
            execution_token=execution_token,
        )
        await recovery_task_service.complete_task(
            db, task, fencing_token=fencing_token, lease_owner=LEASE_OWNER
        )


def _interrupt_approval_id(interrupts) -> UUID | None:
    """从 interrupt 中取审批单 ID；结构不符合预期时返回 None。"""

    if len(interrupts) != 1:
        return None
    value = interrupts[0].value
    if not isinstance(value, dict) or not value.get("approval_id"):
        return None
    try:
        return UUID(str(value["approval_id"]))
    except (TypeError, ValueError):
        return None


async def _pause_or_finish_interrupt(
    task: RecoveryTask,
    run: AgentRun,
    interrupts,
    *,
    fencing_token: int,
    execution_token: int,
) -> None:
    """崩溃恢复停在 interrupt：按最新审批状态决定暂停、重读或终止。

    不能在读取 Checkpoint 后直接相信内存里的旧审批状态：approve/reject
    可能与本 Worker 并发提交。pause_recovering_run() 会在同一个事务里
    锁 Run 与 Approval，再决定是否真正回到 waiting_approval。
    """

    approval_id = _interrupt_approval_id(interrupts)
    if approval_id is None:
        await _fail_recovery(
            task,
            run,
            "Checkpoint 的中断位置缺少可用的审批单信息。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            allowed_status=AgentRunStatus.RECOVERING,
            execution_token=execution_token,
            permanent=True,
        )
        return

    outcome = None
    async with AsyncSessionLocal.begin() as db:
        outcome = await agent_run_service.pause_recovering_run(
            db, run, approval_id, execution_token
        )

    if outcome == "paused":
        # 审批仍待处理：Run 回到 waiting_approval，不自动越过人工决策。
        await _mark_recovery_completed(task, fencing_token=fencing_token)
        return
    if outcome == "resume":
        # 审批在并发事务里已经被决策：释放任务，重新认领后按最新结果恢复。
        async with AsyncSessionLocal.begin() as db:
            await recovery_task_service.release_task(
                db, task, fencing_token=fencing_token, lease_owner=LEASE_OWNER
            )
        return
    if outcome == "terminated":
        await _fail_recovery(
            task,
            run,
            "审批已过期或撤销，禁止继续从 Checkpoint 恢复执行。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            allowed_status=AgentRunStatus.RECOVERING,
            execution_token=execution_token,
            permanent=True,
        )
        return
    if outcome == "invalid":
        await _fail_recovery(
            task,
            run,
            "Checkpoint 中断对应的审批单与 Run 不匹配。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            allowed_status=AgentRunStatus.RECOVERING,
            execution_token=execution_token,
            permanent=True,
        )
        return
    # "skip"：Run 已被取消或接管，任务租约自然过期后由其他 Worker / 取消逻辑处理。
    logger.info("恢复任务 %s 对应的 Run 已不处于可恢复状态。", task.id)


async def _fail_recovery_task_only(
    task: RecoveryTask, error: str, *, fencing_token: int
) -> None:
    """只终止恢复任务，不触碰 Run（用于租户等关联关系不一致的异常数据）。"""

    async with AsyncSessionLocal.begin() as db:
        await recovery_task_service.fail_task(
            db,
            task,
            fencing_token=fencing_token,
            lease_owner=LEASE_OWNER,
            error=error,
            max_attempts=settings.AGENT_RECOVERY_MAX_ATTEMPTS,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            permanent=True,
        )


async def _recover_crashed_run(
    graph, task: RecoveryTask, timeout_seconds: int
) -> None:
    """普通 Worker 崩溃后的统一恢复入口。

    使用原 Run、原 attempt、原 thread_id 读取 Checkpoint：
    - 有中间状态：从最后一个 Checkpoint 继续执行；
    - Graph 已完成但 Run 未写回：直接用最终 State 收尾，不重跑模型/工具；
    - 停在 interrupt：按最新审批状态暂停、恢复或终止；
    - Checkpoint 缺失/读取失败：明确失败，绝不静默创建新线程从头执行。
    """

    fencing_token = task.fencing_token
    async with AsyncSessionLocal() as db:
        run = await db.get(AgentRun, task.run_id)

    if run is None:
        await _mark_recovery_completed(task, fencing_token=fencing_token)
        return
    if run.tenant_id != task.tenant_id:
        # 租户不一致属于异常数据：终止任务，但不修改另一个租户的 Run。
        await _fail_recovery_task_only(
            task, "恢复任务与 Run 的租户不一致。", fencing_token=fencing_token
        )
        return
    if run.status != AgentRunStatus.RECOVERING:
        # Run 已被取消/完成：任务不再有效。
        await _mark_recovery_completed(task, fencing_token=fencing_token)
        return
    if run.attempt != task.attempt:
        # Run 仍处于 recovering 但 attempt 已变化：不能静默留下无任务可用的 Run。
        await _fail_recovery(
            task,
            run,
            "恢复任务与 Run 的 attempt 不一致。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            allowed_status=AgentRunStatus.RECOVERING,
            execution_token=run.execution_token,
            permanent=True,
        )
        return

    config = {
        "configurable": {
            "thread_id": agent_run_service.langgraph_thread_id(run),
        }
    }
    try:
        with run_span(
            "run.checkpoint",
            run,
            attributes={
                "recovery_task_id": str(task.id),
                "checkpoint.operation": "read_state",
            },
        ):
            snapshot = await graph.aget_state(config)
    except Exception:
        logger.exception("Recovery task %s 读取 Checkpoint 失败", task.id)
        await _fail_recovery(
            task,
            run,
            agent_run_service.CHECKPOINT_UNREADABLE_ERROR,
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            allowed_status=AgentRunStatus.RECOVERING,
            execution_token=run.execution_token,
            permanent=True,
        )
        return

    if not snapshot.values and not snapshot.interrupts and not snapshot.next:
        await _fail_recovery(
            task,
            run,
            agent_run_service.CHECKPOINT_MISSING_ERROR,
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            allowed_status=AgentRunStatus.RECOVERING,
            execution_token=run.execution_token,
            permanent=True,
        )
        return

    if snapshot.interrupts:
        await _pause_or_finish_interrupt(
            task,
            run,
            snapshot.interrupts,
            fencing_token=fencing_token,
            execution_token=run.execution_token,
        )
        return

    if not snapshot.next:
        # Graph 已经执行完成，只是 Run 没来得及写回：直接收尾，不重新调用模型或工具。
        await _finalize_from_checkpoint(
            task,
            run,
            snapshot.values,
            fencing_token=fencing_token,
            allowed_status=AgentRunStatus.RECOVERING,
            execution_token=run.execution_token,
        )
        return

    # 中间 Checkpoint 存在：输入为 None，从最后一个保存的状态继续执行。
    context = _build_context(run, recovery=task)
    try:
        with run_span(
            "run.recover",
            run,
            attributes={
                "recovery_task_id": str(task.id),
                "recovery.kind": str(task.kind),
                "checkpoint.continue": True,
            },
        ):
            with bind_run_context(run.id, run.tenant_id, run.attempt):
                state = await asyncio.wait_for(
                    run_ticket_agent(
                        graph,
                        run.message,
                        context,
                        run_id=run.id,
                        attempt=run.attempt,
                        event_session_factory=AsyncSessionLocal,
                        thread_id=agent_run_service.langgraph_thread_id(run),
                        continue_from_checkpoint=True,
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
            allowed_status=AgentRunStatus.RECOVERING,
            execution_token=run.execution_token,
        )
        return
    except Exception:
        logger.exception("Crash recovery task %s failed", task.id)
        await _fail_recovery(
            task,
            run,
            RECOVERY_ERROR,
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            allowed_status=AgentRunStatus.RECOVERING,
            execution_token=run.execution_token,
        )
        return

    if state.get("__interrupt__"):
        await _pause_or_finish_interrupt(
            task,
            run,
            state["__interrupt__"],
            fencing_token=fencing_token,
            execution_token=run.execution_token,
        )
        return

    if state["task_status"] != "completed":
        await _fail_recovery(
            task,
            run,
            state["error"] or "Agent 执行失败。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            allowed_status=AgentRunStatus.RECOVERING,
            execution_token=run.execution_token,
        )
        return

    async with AsyncSessionLocal.begin() as db:
        locked = await run_event_service.lock_writable_run(
            db, run.id, run.attempt, execution_token=run.execution_token
        )
        if locked is None:
            logger.warning("Run %s 执行权已失效，放弃写回结果。", run.id)
            return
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
            allowed_status=AgentRunStatus.RECOVERING,
            execution_token=run.execution_token,
        )
        await recovery_task_service.complete_task(
            db, task, fencing_token=fencing_token, lease_owner=LEASE_OWNER
        )
    logger.info("Crash recovery task %s completed", task.id)


async def recover_task(graph, task: RecoveryTask, timeout_seconds: int) -> None:
    """统一恢复入口：按任务来源分派到审批恢复或崩溃恢复。

    RecoverTask 已经被认领，fencing_token 是本次认领的令牌；
    旧 Worker 的令牌在重新认领后会失效，无法写回结果。
    """

    if task.kind == RecoveryTaskKind.CRASH:
        await _recover_crashed_run(graph, task, timeout_seconds)
        return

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
            execution_token=run.execution_token,
        )
        return
    if approval.tenant_id != run.tenant_id or approval.run_id != run.id:
        await _fail_recovery(
            task,
            run,
            "审批单与 Run 的租户或关联关系不一致。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            execution_token=run.execution_token,
        )
        return
    if approval.status not in (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED):
        await _fail_recovery(
            task,
            run,
            "审批状态不允许恢复执行。",
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            execution_token=run.execution_token,
        )
        return

    config = {
        "configurable": {
            "thread_id": agent_run_service.langgraph_thread_id(run),
        }
    }
    try:
        with run_span(
            "run.checkpoint",
            run,
            attributes={
                "recovery_task_id": str(task.id),
                "checkpoint.operation": "read_state",
            },
        ):
            snapshot = await graph.aget_state(config)
    except Exception:
        logger.exception("Recovery task %s 读取 Checkpoint 失败", task.id)
        await _fail_recovery(
            task,
            run,
            agent_run_service.CHECKPOINT_UNREADABLE_ERROR,
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            execution_token=run.execution_token,
            permanent=True,
        )
        return
    if not snapshot.values and not snapshot.interrupts:
        await _fail_recovery(
            task,
            run,
            agent_run_service.CHECKPOINT_MISSING_ERROR,
            fencing_token=fencing_token,
            retry_delay_seconds=settings.AGENT_RECOVERY_LEASE_SECONDS // 2,
            execution_token=run.execution_token,
            permanent=True,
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
                execution_token=run.execution_token,
                permanent=True,
            )
            return
        resume = _resume_value(approval)
        continue_from_checkpoint = False
    elif not snapshot.next:
        # Graph 已经执行完成，只是 Run 没来得及收尾：不再执行 Graph。
        await _finalize_from_checkpoint(
            task,
            run,
            snapshot.values,
            fencing_token=fencing_token,
            execution_token=run.execution_token,
        )
        return
    else:
        # 中断已经被上次恢复消费，但后续节点失败：从最后一个 Checkpoint
        # 继续执行（输入为 None），而不是重新跑一个新 Run。
        resume = None
        continue_from_checkpoint = True

    context = _build_context(run, recovery=task)
    try:
        with run_span(
            "run.recover",
            run,
            attributes={
                "recovery_task_id": str(task.id),
                "recovery.kind": str(task.kind),
                "checkpoint.continue": continue_from_checkpoint,
                "approval_id": str(approval.id),
            },
        ):
            with bind_run_context(run.id, run.tenant_id, run.attempt):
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
            execution_token=run.execution_token,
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
            execution_token=run.execution_token,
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
            execution_token=run.execution_token,
        )
        return

    # 工具的业务写入已经在工具自己的短事务里提交；这里只写 Run 结果与任务状态。
    async with AsyncSessionLocal.begin() as db:
        locked = await run_event_service.lock_writable_run(
            db, run.id, run.attempt, execution_token=run.execution_token
        )
        if locked is None:
            logger.warning("Run %s 执行权已失效，放弃写回结果。", run.id)
            return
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
            execution_token=run.execution_token,
        )
        await recovery_task_service.complete_task(
            db, task, fencing_token=fencing_token, lease_owner=LEASE_OWNER
        )
    logger.info("Recovery task %s completed", task.id)


async def serve(shutdown: GracefulShutdown | None = None) -> None:
    """初始化 Checkpointer 和图，循环处理过期、恢复任务与新 Run。

    收到 SIGTERM / SIGINT 后停止领取新任务；当前 Run（执行或恢复）在
    宽限期内尽量完成，超时取消后交由租约过期与崩溃恢复机制接管
    （取消 == 崩溃：execution_token / fencing token 保证旧执行无法写回）。
    """

    shutdown = shutdown or GracefulShutdown()
    shutdown.install()
    # 可观测性初始化：日志/Trace/指标失败都不会阻断 Worker 启动。
    health, metrics_server = setup_worker_observability(engine)
    probe_task = asyncio.create_task(dependency_probe_loop(engine))
    # 心跳由独立任务维护：执行长任务期间主循环无法回到顶部，
    # 不能依赖每轮循环里的 beat()。
    heartbeat = HeartbeatLoop(health)
    await heartbeat.start()

    configure_langsmith_tracing()
    resources = await create_checkpointer()
    graph = build_ticket_agent_graph(
        create_ticket_agent_model(), checkpointer=resources.saver
    )
    timeout_seconds = settings.AGENT_RUN_TIMEOUT_SECONDS
    lease_seconds = settings.AGENT_RECOVERY_LEASE_SECONDS
    logger.info("Agent Run Worker started (%s)", LEASE_OWNER)
    tick = 0
    try:
        while not shutdown.requested:
            try:
                tick += 1
                async with AsyncSessionLocal.begin() as db:
                    expired = await agent_run_service.expire_runs(db)
                    await approval_service.expire_approvals(db)
                    if tick % 5 == 1:
                        # 审批等待数量：低频采样，避免每轮都增加一次查询。
                        AGENT_APPROVALS_WAITING.set(
                            await approval_service.count_pending(db)
                        )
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
                if expired:
                    WORKER_LEASE_EXPIRED.inc(expired)
                if task is not None:
                    logger.info(
                        "Recovery task %s attempt %s claimed", task.id, task.attempts
                    )
                    WORKER_RECOVERY_TASKS.labels(
                        kind=str(task.kind), outcome="claimed"
                    ).inc()
                    if task.kind == RecoveryTaskKind.CRASH:
                        WORKER_RUNS_RECOVERED.inc()
                    outcome, _ = await shutdown.drain(
                        recover_task(graph, task, timeout_seconds)
                    )
                    if outcome == DrainOutcome.TIMEOUT:
                        # 恢复任务被取消：任务租约过期后由其他 Worker 重新认领。
                        return
                    continue
                if run is not None:
                    WORKER_RUNS_CLAIMED.inc()
                    logger.info(
                        "Agent Run %s attempt %s running", run.id, run.attempt
                    )
                    outcome, _ = await shutdown.drain(
                        execute_run(graph, run, timeout_seconds)
                    )
                    if outcome == DrainOutcome.TIMEOUT:
                        # Run 被取消：停留在 running 状态，执行权令牌校验
                        # 与租约过期机制保证它由恢复流程接管，不会被重复执行。
                        return
                    continue
            except SQLAlchemyError:
                logger.exception("Agent Run Worker database operation failed")
            # 可中断空闲等待：信号到达时立即进入退出流程。
            await shutdown.wait(POLL_INTERVAL)
    finally:
        await heartbeat.stop()
        probe_task.cancel()
        with suppress(asyncio.CancelledError):
            await probe_task
        stop_metrics_server(metrics_server)
        await resources.aclose()
        await engine.dispose()
        shutdown_observability()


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
