"""维护数据库里的 Run 记录。API 提交和查询，Worker 领取并写回执行结果。"""

from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalDecision, ApprovalStatus
from app.models.recovery_task import RecoveryTask, RecoveryTaskStatus
from app.models.run_event import RunEventType
from app.services import recovery_task_service
from app.services.run_event_service import record_approval_event, record_status_event

RUN_PERMISSION = "ticket:read"
MAX_ATTEMPTS = 3
TIMEOUT_ERROR = "Agent Run 执行超时。"
APPROVAL_TIMEOUT_ERROR = "审批超时，Agent Run 已终止。"
# 崩溃恢复任务无法找到可用 Checkpoint 时的明确失败文案。
CHECKPOINT_MISSING_ERROR = "没有可用的 Checkpoint，拒绝从头重复执行。"
CHECKPOINT_UNREADABLE_ERROR = "读取 Checkpoint 失败，无法确认安全的恢复位置。"


def langgraph_thread_id_for_attempt(run: AgentRun, attempt: int) -> str:
    """返回指定执行尝试使用的 Checkpoint 线程 ID。

    历史轨迹回放需要按 Attempt 只读查询 Checkpoint，thread_id 一律由
    服务端用 Run 的基础线程 ID + Attempt 计算，绝不接受客户端传入。
    """

    return f"{run.thread_id}-a{attempt}"


def langgraph_thread_id(run: AgentRun) -> str:
    """返回本次尝试使用的 Checkpoint 线程 ID。

    基础 thread_id 在每个 Run 创建时由数据库生成；拼接 attempt 后，
    同一次尝试的审批恢复始终回到原线程，而重试产生的新尝试不会读到旧
    Checkpoint 的中间状态。
    """

    return langgraph_thread_id_for_attempt(run, run.attempt)


class RunConflict(ValueError):
    """Run 当前状态或提交参数与操作冲突。"""


async def enqueue_run(
    db: AsyncSession,
    tenant_id: UUID,
    user_id: UUID,
    message: str,
    idempotency_key: str | None,
    *,
    trace_parent: str | None = None,
    trace_state: str | None = None,
) -> AgentRun:
    """把消息保存为待执行的 Run，提交事务后返回记录。

    同一发起人用相同幂等键重发相同消息时返回原记录。
    如果这个键对应另一条消息，则抛出 RunConflict，由 API 返回 409。

    trace_parent / trace_state 是创建该 Run 的 API 请求的 W3C 上下文。
    它们只用于跨进程 Trace 关联，不参与鉴权，也不影响任务状态与租约语义。
    """

    statement = insert(AgentRun).values(
        tenant_id=tenant_id,
        user_id=user_id,
        message=message,
        idempotency_key=idempotency_key,
        trace_parent=trace_parent,
        trace_state=trace_state,
    )
    if idempotency_key is not None:
        # 用数据库唯一约束处理并发提交。两个请求同时插入时，也只会创建一条 Run。
        statement = statement.on_conflict_do_nothing(
            constraint="uq_agent_runs_idempotency_key"
        )

    # .returning(AgentRun) 让数据库在插入成功后，顺便把整条新记录返回来。
    # db.scalar(...) 异步执行这条语句，并直接取出返回的那一个 AgentRun 实例。
    run = await db.scalar(statement.returning(AgentRun))
    if run is None:
        # 幂等命中旧记录：没有发生状态变化，不追加新的 queued 事件。
        run = (
            await db.scalars(
                select(AgentRun).where(
                    AgentRun.tenant_id == tenant_id,
                    AgentRun.user_id == user_id,
                    AgentRun.idempotency_key == idempotency_key,
                )
            )
        ).one()
        if run.message != message:
            raise RunConflict("该幂等键已用于另一条消息。")
    else:
        # 新插入的行由本次事务持锁，事件和 Run 一起提交。
        await record_status_event(
            db, run.id, status=AgentRunStatus.QUEUED, attempt=run.attempt
        )

    # 提交后，Worker 才能用自己的数据库会话读到新 Run。
    await db.commit()
    return run


def _owned_runs(tenant_id: UUID, user_id: UUID):
    """构造按租户和发起人限定范围的查询，供用户侧的读取和更新复用。"""

    return select(AgentRun).where(
        AgentRun.tenant_id == tenant_id, AgentRun.user_id == user_id
    )


async def get_run(
    db: AsyncSession, tenant_id: UUID, user_id: UUID, run_id: UUID
) -> AgentRun | None:
    """按编号查找本人发起的 Run。查询范围内没有这条记录时返回 None。"""

    return await db.scalar(_owned_runs(tenant_id, user_id).where(AgentRun.id == run_id))


async def list_runs(
    db: AsyncSession, tenant_id: UUID, user_id: UUID, page: int, page_size: int
) -> list[AgentRun]:
    """按创建时间倒序分页列出本人发起的 Run，页码从 1 开始。"""

    runs = await db.scalars(
        _owned_runs(tenant_id, user_id)
        .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(runs)


async def cancel_run(
    db: AsyncSession, tenant_id: UUID, user_id: UUID, run_id: UUID
) -> AgentRun | None:
    """取消排队中或执行中的 Run，重复取消时返回已有记录。

    返回 None 表示当前用户查不到这条 Run。已完成或失败时抛出 RunConflict。
    """

    # 锁住目标行，保证检查状态到提交取消之间，Worker 无法同时写入完成状态。
    run = await db.scalar(
        _owned_runs(tenant_id, user_id).where(AgentRun.id == run_id).with_for_update()
    )
    if run is None or run.status == AgentRunStatus.CANCELLED:
        return run
    if run.status not in (
        AgentRunStatus.QUEUED,
        AgentRunStatus.RUNNING,
        AgentRunStatus.RECOVERING,
        AgentRunStatus.WAITING_APPROVAL,
    ):
        raise RunConflict("只有排队中、执行中、恢复中或等待审批的 Run 可以取消。")

    # 审批等待期间取消：同一事务内把未完成审批与恢复任务一起收尾。
    # 锁顺序与审批服务保持一致：先 Run，再 Approval / RecoveryTask。
    now = await db.scalar(select(func.clock_timestamp()))
    approvals = (
        await db.scalars(
            select(Approval)
            .where(
                Approval.run_id == run.id,
                Approval.tenant_id == tenant_id,
                Approval.status == ApprovalStatus.PENDING,
            )
            .with_for_update()
        )
    ).all()
    for approval in approvals:
        approval.status = ApprovalStatus.CANCELLED
        approval.decision = ApprovalDecision.CANCELLED
        approval.decided_at = now
        await record_approval_event(
            db,
            run.id,
            event_type=RunEventType.APPROVAL_CANCELLED,
            attempt=approval.attempt,
            approval_id=approval.id,
        )

    await db.execute(
        update(RecoveryTask)
        .where(
            RecoveryTask.run_id == run.id,
            RecoveryTask.status.in_(
                [RecoveryTaskStatus.PENDING, RecoveryTaskStatus.RUNNING]
            ),
        )
        .values(
            status=RecoveryTaskStatus.CANCELLED,
            lease_owner=None,
            lease_expires_at=None,
            updated_at=func.clock_timestamp(),
        )
    )

    # 记录取消时间，更新状态为已取消，并清除截止时间。
    # 同时递增执行权令牌：取消前已经启动的 Worker 不能再写回结果或业务副作用。
    run.status = AgentRunStatus.CANCELLED
    run.finished_at = now
    run.deadline_at = None
    run.execution_token = run.execution_token + 1
    await record_status_event(
        db, run.id, status=AgentRunStatus.CANCELLED, attempt=run.attempt
    )
    await db.commit()
    return run


async def retry_run(
    db: AsyncSession, tenant_id: UUID, user_id: UUID, run_id: UUID, attempt: int
) -> AgentRun | None:
    """将指定的失败尝试退回队列，沿用原 Run ID。

    attempt 是客户端从详情里读到的失败尝试编号。只有当前失败尝试匹配且
    未达到次数上限时才重新排队。下一次领取时由 Worker 增加编号。
    """

    run = await db.scalar(
        _owned_runs(tenant_id, user_id).where(AgentRun.id == run_id).with_for_update()
    )
    if run is None:
        return None
    if run.status != AgentRunStatus.FAILED or run.attempt != attempt:
        raise RunConflict("只能重试当前失败的尝试。")
    if run.attempt >= MAX_ATTEMPTS:
        raise RunConflict("该 Run 已达到尝试次数上限。")

    run.status = AgentRunStatus.QUEUED
    run.started_at = None
    run.finished_at = None
    run.error = None
    # 沿用失败尝试号；Worker 下次领取时才递增。旧 failed 事件保持不变。
    await record_status_event(
        db, run.id, status=AgentRunStatus.QUEUED, attempt=run.attempt
    )
    await db.commit()
    return run


async def merge_citations(
    db: AsyncSession,
    run_id: UUID,
    tenant_id: UUID,
    citations: list[dict],
    attempt: int | None = None,
) -> None:
    """把知识检索引用合并进 Run 结果，按 citation_id 去重。

    引用在检索发生时即写入 Run（与知识事件同一事务），因此：
    - 审批恢复/Worker 崩溃后仍能读到已完成检索的引用；
    - 模型无法伪造 citation_id，前端也不依赖模型输出拼装来源。
    - attempt 非空时给每条引用标注来源尝试，轨迹回放按 Attempt 展示引用。
    """

    if not citations:
        return
    run = await db.scalar(
        select(AgentRun).where(
            AgentRun.id == run_id, AgentRun.tenant_id == tenant_id
        )
    )
    if run is None:
        return
    if attempt is not None:
        citations = [
            {**item, "attempt": attempt}
            if isinstance(item, dict)
            else item
            for item in citations
        ]
    merged: dict[str, dict] = {}
    for item in run.citations or []:
        if isinstance(item, dict) and item.get("citation_id"):
            merged[item["citation_id"]] = item
    for item in citations:
        if isinstance(item, dict) and item.get("citation_id"):
            merged[item["citation_id"]] = item
    run.citations = list(merged.values())


async def claim_next_run(db: AsyncSession, timeout_seconds: int) -> AgentRun | None:
    """领取最早的一条可用 Run，记录开始时间、截止时间和尝试编号。

    没有可领取的任务时返回 None。调用方提交领取事务后再执行 Agent。
    """

    queued_run = (
        select(AgentRun.id)
        .where(AgentRun.status == AgentRunStatus.QUEUED)
        .order_by(AgentRun.created_at, AgentRun.id)
        .limit(1)
        # 遇到另一个 Worker 正在领取的行就跳过，继续找下一条待执行任务。
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    run = await db.scalar(
        update(AgentRun)
        .where(AgentRun.id == queued_run)
        .values(
            status=AgentRunStatus.RUNNING,
            attempt=AgentRun.attempt + 1,
            # 每次领取都发一个新令牌；旧 Worker 即使仍在运行也不能再写回。
            execution_token=AgentRun.execution_token + 1,
            started_at=func.clock_timestamp(),
            deadline_at=func.clock_timestamp() + timedelta(seconds=timeout_seconds),
        )
        .returning(AgentRun)
    )
    if run is not None:
        # RETURNING 拿到的是递增后的 attempt 与 execution_token；UPDATE 已锁住该行，取号安全。
        await record_status_event(
            db, run.id, status=AgentRunStatus.RUNNING, attempt=run.attempt
        )
    return run


def _running_attempt(run: AgentRun):
    """构造当前执行尝试的匹配条件，防止旧 Worker 写回已经重试的 Run。"""

    return (
        AgentRun.id == run.id,
        AgentRun.status == AgentRunStatus.RUNNING,
        AgentRun.attempt == run.attempt,
    )


async def is_running(db: AsyncSession, run: AgentRun) -> bool:
    """读取数据库中的最新状态，确认这一次尝试仍在执行。"""

    return (
        await db.scalar(select(AgentRun.id).where(*_running_attempt(run))) is not None
    )


async def complete_run(
    db: AsyncSession,
    run: AgentRun,
    *,
    result: str,
    ticket_id: UUID | None,
    allowed_status: AgentRunStatus = AgentRunStatus.RUNNING,
    execution_token: int | None = None,
) -> bool:
    """写入成功结果并返回是否更新到目标行，事务由调用方提交。

    只有同一个尝试仍在执行（或仍在等待审批/恢复的同一 attempt）时才能完成。
    execution_token 非空时还必须匹配当前执行权；旧 Worker 的迟到写回返回 False。
    返回 False 时调用方应放弃本次写回。
    """

    conditions = [
        AgentRun.id == run.id,
        AgentRun.status == allowed_status,
        AgentRun.attempt == run.attempt,
    ]
    if execution_token is not None:
        conditions.append(AgentRun.execution_token == execution_token)
    completed_id = await db.scalar(
        update(AgentRun)
        .where(*conditions)
        .values(
            status=AgentRunStatus.COMPLETED,
            result=result,
            ticket_id=ticket_id,
            finished_at=func.clock_timestamp(),
            deadline_at=None,
        )
        .returning(AgentRun.id)
    )
    if completed_id is not None:
        # 状态确实变成了 completed，才留下这条事件。它和结果在同一个事务里。
        await record_status_event(
            db, run.id, status=AgentRunStatus.COMPLETED, attempt=run.attempt
        )
    return completed_id is not None


async def pause_run(
    db: AsyncSession,
    run: AgentRun,
    *,
    execution_token: int | None = None,
) -> bool:
    """把正在执行的 Run 标记为等待审批，事务由调用方提交。

    清除截止时间、保留 attempt 与 thread_id：清理 deadline 后 Worker 不再
    占用执行资源，审批超时由独立的过期扫描处理。已经是 WAITING_APPROVAL
    的同一尝试直接返回 True，不重复写状态事件。
    """

    if run.status == AgentRunStatus.WAITING_APPROVAL:
        current_attempt = await db.scalar(
            select(AgentRun.attempt).where(
                AgentRun.id == run.id,
                AgentRun.status == AgentRunStatus.WAITING_APPROVAL,
            )
        )
        return current_attempt == run.attempt

    # 暂停前审批已经被过期/撤销时，没有可等待的审批单：
    # 直接把 Run 判为失败，避免永久停在 waiting_approval。
    pending_approvals = await db.scalar(
        select(func.count())
        .select_from(Approval)
        .where(
            Approval.run_id == run.id,
            Approval.attempt == run.attempt,
            Approval.status == ApprovalStatus.PENDING,
        )
    )
    if pending_approvals == 0:
        await fail_run(db, run, APPROVAL_TIMEOUT_ERROR)
        return True

    conditions = [
        AgentRun.id == run.id,
        AgentRun.status == AgentRunStatus.RUNNING,
        AgentRun.attempt == run.attempt,
    ]
    if execution_token is not None:
        conditions.append(AgentRun.execution_token == execution_token)
    updated_id = await db.scalar(
        update(AgentRun)
        .where(*conditions)
        .values(
            status=AgentRunStatus.WAITING_APPROVAL,
            deadline_at=None,
            finished_at=None,
        )
        .returning(AgentRun.id)
    )
    if updated_id is None:
        return False

    await record_status_event(
        db, run.id, status=AgentRunStatus.WAITING_APPROVAL, attempt=run.attempt
    )
    return True


def _failed_values(error: str) -> dict:
    """生成失败终态所需字段，供执行异常和超时扫描共用。"""

    return {
        "status": AgentRunStatus.FAILED,
        "error": error,
        "finished_at": func.clock_timestamp(),
        "deadline_at": None,
    }


async def fail_run(
    db: AsyncSession,
    run: AgentRun,
    error: str,
    *,
    allowed_status: AgentRunStatus = AgentRunStatus.RUNNING,
    execution_token: int | None = None,
) -> bool:
    """记录当前尝试的失败原因，返回是否更新成功，由调用方提交事务。

    execution_token 非空时还必须匹配当前执行权，旧 Worker 不能把已被
    接管或取消的 Run 改写成失败。
    """

    conditions = [
        AgentRun.id == run.id,
        AgentRun.status == allowed_status,
        AgentRun.attempt == run.attempt,
    ]
    if execution_token is not None:
        conditions.append(AgentRun.execution_token == execution_token)
    failed_id = await db.scalar(
        update(AgentRun)
        .where(*conditions)
        .values(**_failed_values(error))
        .returning(AgentRun.id)
    )
    if failed_id is not None:
        # 失败原因写进事件后，不会被之后的重试清空，事后仍能查到。
        await record_status_event(
            db, run.id, status=AgentRunStatus.FAILED, attempt=run.attempt, error=error
        )
    return failed_id is not None


async def expire_runs(db: AsyncSession) -> int:
    """把超过截止时间的 RUNNING Run 交给崩溃恢复，由调用方提交事务。

    Worker 进程中途退出时，后续 Worker 用这次扫描接管执行权：
    1. 递增 execution_token，旧 Worker 的写回立即失效；
    2. Run 从 running 变为 recovering，清除 deadline，避免被重复扫描；
    3. 创建一条 kind='crash' 的持久化恢复任务，由任意 Worker 领取后从
       原 thread_id 的 Checkpoint 继续执行。

    不为超时 Run 取消待审批单：如果 Worker 恰好崩溃在 interrupt 上，
    恢复任务会读取 Checkpoint 与审批状态，重新回到等待审批，而不是
    自动越过人工决策。SKIP LOCKED 让多个 Worker 分工，避免重复扫描。

    返回本次实际接管的数量，供观测指标使用（不改变任何状态语义）。
    """

    expired = (
        await db.execute(
            select(AgentRun.id, AgentRun.attempt, AgentRun.tenant_id)
            .where(
                AgentRun.status == AgentRunStatus.RUNNING,
                AgentRun.deadline_at <= func.statement_timestamp(),
            )
            .with_for_update(skip_locked=True)
        )
    ).all()
    expired_count = 0
    for run_id, attempt, tenant_id in expired:
        # 行已被上面的 SELECT FOR UPDATE 锁住。先取消该 Run 尚未完成的
        # 审批恢复任务，把执行权统一交给即将创建的崩溃恢复任务；
        # 已经存在的崩溃恢复任务不能被取消（偏唯一索引不允许重复创建）。
        # 锁顺序保持 AgentRun → RecoveryTask，与工具事务一致。
        await recovery_task_service.cancel_approval_tasks_for_run(db, run_id)

        updated_id = await db.scalar(
            update(AgentRun)
            .where(
                AgentRun.id == run_id,
                AgentRun.status == AgentRunStatus.RUNNING,
                AgentRun.attempt == attempt,
            )
            .values(
                status=AgentRunStatus.RECOVERING,
                deadline_at=None,
                finished_at=None,
                error=None,
                execution_token=AgentRun.execution_token + 1,
            )
            .returning(AgentRun.id)
        )
        if updated_id is None:
            # 行状态已被并发修改（取消/重试）：不创建恢复任务。
            continue
        await record_status_event(
            db, run_id, status=AgentRunStatus.RECOVERING, attempt=attempt
        )
        await recovery_task_service.enqueue_run_recovery_task(
            db, tenant_id=tenant_id, run_id=run_id, attempt=attempt
        )
        expired_count += 1
    return expired_count


async def pause_recovering_run(
    db: AsyncSession,
    run: AgentRun,
    approval_id: UUID,
    execution_token: int | None,
) -> str:
    """崩溃恢复过程中发现 Graph 停在 interrupt：按最新审批状态决定收尾方式。

    返回：
    - "paused"：审批仍为 pending，Run 已回到 waiting_approval，不越过审批；
    - "resume"：审批在并发事务里已经被决策，当前 Worker 应释放任务，
      由下一次认领重新读取 Checkpoint 并恢复，避免用过期状态暂停；
    - "terminated"：审批已过期/撤销，禁止继续执行；
    - "invalid"：审批单与 Run 不匹配；
    - "skip"：Run 已不在当前 attempt 的 recovering 状态（被取消或接管）。
    """

    locked = await db.scalar(
        select(AgentRun)
        .where(AgentRun.id == run.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        locked is None
        or locked.status != AgentRunStatus.RECOVERING
        or locked.attempt != run.attempt
        or (
            execution_token is not None
            and locked.execution_token != execution_token
        )
    ):
        return "skip"

    approval = await db.scalar(
        select(Approval)
        .where(Approval.id == approval_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        approval is None
        or approval.run_id != run.id
        or approval.tenant_id != run.tenant_id
        or approval.attempt != run.attempt
    ):
        return "invalid"

    if approval.status == ApprovalStatus.PENDING:
        locked.status = AgentRunStatus.WAITING_APPROVAL
        locked.deadline_at = None
        locked.finished_at = None
        await record_status_event(
            db, run.id, status=AgentRunStatus.WAITING_APPROVAL, attempt=run.attempt
        )
        return "paused"

    if approval.status in (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED):
        return "resume"

    return "terminated"
