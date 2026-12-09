"""人工审批的创建、查询、批准、拒绝、撤销与过期处理。

并发安全依赖数据库行锁：审批、取消、过期扫描都按
AgentRun → Approval 的固定顺序加锁，PENDING 只能成功流转一次。
"""

from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.approval import Approval, ApprovalDecision, ApprovalStatus
from app.models.audit_log import AuditResult
from app.models.run_event import RunEventType
from app.services import (
    after_sales_approval_sync,
    audit_service,
    recovery_task_service,
)
from app.services.business_approval_service import BUSINESS_APPROVAL_TYPE
from app.services.agent_run_service import APPROVAL_TIMEOUT_ERROR
from app.services.run_event_service import record_approval_event, record_status_event


class ApprovalNotFound(LookupError):
    """审批单不存在，或不在当前租户内。"""


# 独立的审批权限，与工单权限分离，便于职责分工。
APPROVAL_PERMISSION = "agent:approve"


class ApprovalConflict(ValueError):
    """审批单当前状态与操作冲突。"""


class ApprovalForbidden(PermissionError):
    """审批人没有执行该操作的资格。"""


async def count_pending(db: AsyncSession) -> int:
    """统计当前等待人工决策的审批数量，仅用于观测指标。"""

    return (
        await db.scalar(
            select(func.count())
            .select_from(Approval)
            .where(Approval.status == ApprovalStatus.PENDING)
        )
    ) or 0


async def get_approval(
    db: AsyncSession, tenant_id: UUID, approval_id: UUID, *, for_update: bool = False
) -> Approval:
    """按租户读取审批单，跨租户访问一律视为不存在。"""

    statement = select(Approval).where(
        Approval.id == approval_id, Approval.tenant_id == tenant_id
    )
    if for_update:
        # populate_existing 强制刷新身份映射里的旧对象：
        # 并发审批时不能读到本会话缓存中已经过期的 PENDING。
        statement = statement.with_for_update().execution_options(
            populate_existing=True
        )
    approval = await db.scalar(statement)
    if approval is None:
        raise ApprovalNotFound("审批单不存在")
    return approval


async def list_approvals(
    db: AsyncSession,
    tenant_id: UUID,
    *,
    page: int,
    page_size: int,
    status: str | None = None,
    run_id: UUID | None = None,
) -> list[Approval]:
    """分页列出当前租户的审批单，按创建时间倒序。"""

    statement = select(Approval).where(Approval.tenant_id == tenant_id)
    if status is not None:
        statement = statement.where(Approval.status == status)
    if run_id is not None:
        statement = statement.where(Approval.run_id == run_id)
    approvals = await db.scalars(
        statement.order_by(Approval.created_at.desc(), Approval.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(approvals)


async def create_pending_approval(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    run_id: UUID,
    attempt: int,
    tool_call_id: str,
    tool_name: str,
    title: str,
    description: str | None,
    payload_snapshot: dict,
    requested_by: UUID,
    approval_type: str = "tool_call",
    execution_token: int | None = None,
) -> Approval:
    """在工具执行前创建审批单，事务由调用方控制。

    同一个 (run_id, attempt, tool_call_id) 只会有一条审批：
    唯一约束命中时返回已有记录，恢复执行不会重复创建审批。
    execution_token 非空时同时校验执行权，旧 Worker 不能在 Run 被接管后
    再创建新的审批单。
    """

    # 与取消、过期扫描保持相同锁顺序：先锁 AgentRun。
    run = await db.scalar(
        select(AgentRun)
        .where(AgentRun.id == run_id, AgentRun.tenant_id == tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None or run.attempt != attempt:
        raise ApprovalConflict("Run 的当前尝试与审批请求不一致。")
    if execution_token is not None and run.execution_token != execution_token:
        raise ApprovalConflict("Run 的执行权已被接管，不能创建审批。")
    if run.status not in (
        AgentRunStatus.RUNNING,
        AgentRunStatus.RECOVERING,
        AgentRunStatus.WAITING_APPROVAL,
    ):
        raise ApprovalConflict("Run 当前状态不允许创建审批。")

    expires_at = await db.scalar(
        select(func.clock_timestamp())
    ) + timedelta(seconds=settings.AGENT_APPROVAL_TIMEOUT_SECONDS)

    statement = (
        insert(Approval)
        .values(
            tenant_id=tenant_id,
            run_id=run_id,
            attempt=attempt,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            status=ApprovalStatus.PENDING,
            approval_type=approval_type,
            title=title,
            description=description,
            payload_snapshot=payload_snapshot,
            requested_by=requested_by,
            expires_at=expires_at,
        )
        .on_conflict_do_nothing(constraint="uq_approvals_run_attempt_tool_call")
        .returning(Approval)
    )
    approval = await db.scalar(statement)
    if approval is not None:
        await record_approval_event(
            db,
            run_id,
            event_type=RunEventType.APPROVAL_REQUESTED,
            attempt=attempt,
            approval_id=approval.id,
        )
        # 只有真正新建审批时记审计；唯一约束命中后复用的旧审批不重复记录。
        await audit_service.record_audit(
            db,
            tenant_id=tenant_id,
            actor_id=requested_by,
            action=audit_service.APPROVAL_REQUESTED,
            resource_type="approval",
            resource_id=approval.id,
            run_id=run_id,
            result=AuditResult.SUCCESS,
            after_snapshot={
                "status": approval.status,
                "approval_type": approval.approval_type,
                "tool_name": approval.tool_name,
                "attempt": attempt,
            },
        )
        return approval

    return await db.scalar(
        select(Approval).where(
            Approval.run_id == run_id,
            Approval.attempt == attempt,
            Approval.tool_call_id == tool_call_id,
        )
    )


async def get_approval_for_tool_call(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    run_id: UUID,
    attempt: int,
    tool_call_id: str,
) -> Approval | None:
    """读取某次工具调用对应的审批单，供恢复执行前重新验证。"""

    return await db.scalar(
        select(Approval).where(
            Approval.tenant_id == tenant_id,
            Approval.run_id == run_id,
            Approval.attempt == attempt,
            Approval.tool_call_id == tool_call_id,
        )
    )


async def _lock_run_and_approval(
    db: AsyncSession, tenant_id: UUID, approval_id: UUID
) -> tuple[AgentRun | None, Approval]:
    """按 Run → Approval 的固定顺序加锁，避免与取消/过期扫描互相死锁。

    业务审批没有关联 Run，只锁审批单本身。
    """

    preview = await get_approval(db, tenant_id, approval_id)
    run = None
    if preview.run_id is not None:
        run = await db.scalar(
            select(AgentRun)
            .where(AgentRun.id == preview.run_id, AgentRun.tenant_id == tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    approval = await get_approval(db, tenant_id, approval_id, for_update=True)
    if preview.run_id is not None and approval.run_id != preview.run_id:
        raise ApprovalConflict("审批单关联的 Run 不一致。")
    return run, approval


def _is_business_approval(approval: Approval) -> bool:
    return approval.approval_type == BUSINESS_APPROVAL_TYPE


def _ensure_can_decide(
    run: AgentRun | None, approval: Approval, approver_id: UUID
) -> None:
    """审批人与 Run 状态校验；申请人不允许审批自己的请求。"""

    if approval.requested_by == approver_id:
        raise ApprovalForbidden("申请人不能审批自己发起的请求。")
    # 业务审批不依赖 Agent Run：状态推进由售后 Worker 负责。
    if _is_business_approval(approval):
        return
    if run is None:
        raise ApprovalConflict("审批单关联的 Run 不存在。")
    if run.status not in (
        AgentRunStatus.WAITING_APPROVAL,
        AgentRunStatus.RUNNING,
        AgentRunStatus.RECOVERING,
    ):
        raise ApprovalConflict("Run 当前状态不允许审批。")
    if run.attempt != approval.attempt:
        raise ApprovalConflict("审批单的执行尝试与 Run 不一致。")


async def _create_recovery_task(
    db: AsyncSession, approval: Approval, run: AgentRun | None
) -> None:
    """审批决策后创建唯一恢复任务，与审批更新在同一事务提交。

    Run 处于 recovering 时已经有崩溃恢复任务在接管执行权；审批结果只需要
    持久化，恢复任务会在下一次认领时重新读取审批状态并按决策继续，
    这里不能再创建第二条并行恢复任务。
    """

    if run is not None and run.status == AgentRunStatus.RECOVERING:
        return
    await recovery_task_service.enqueue_recovery_task(
        db,
        tenant_id=approval.tenant_id,
        run_id=approval.run_id,
        approval_id=approval.id,
        attempt=approval.attempt,
    )


async def _is_expired(db: AsyncSession, approval: Approval) -> bool:
    """用数据库时间判断审批是否已过期，避免应用进程本地时钟偏差。"""

    now = await db.scalar(select(func.clock_timestamp()))
    return approval.expires_at <= now


async def _expire_locked_approval(
    db: AsyncSession, approval: Approval, run: AgentRun | None
) -> None:
    """在已锁定的审批单上完成过期流转，事务由调用方提交。

    与后台 expire_approvals() 使用同一套行锁与状态判断：谁先拿到锁谁完成
    流转，另一个事务随后看到 EXPIRED，不会再写第二条 approval_expired 事件。
    等待中的 Run 同步判为失败，避免留下无人处理的 waiting_approval。
    """

    now = await db.scalar(select(func.clock_timestamp()))
    approval.status = ApprovalStatus.EXPIRED
    approval.decision = ApprovalDecision.EXPIRED
    approval.decided_by = None
    approval.decided_at = now
    approval.rejection_reason = None

    if approval.run_id is not None:
        await record_approval_event(
            db,
            approval.run_id,
            event_type=RunEventType.APPROVAL_EXPIRED,
            attempt=approval.attempt,
            approval_id=approval.id,
        )
    # 过期审批不会产生恢复任务；若此前误建了任务，一并取消。
    await recovery_task_service.cancel_tasks_for_approval(db, approval.id)
    # Run 不会恢复执行，业务单据必须在这里同步取消。
    await after_sales_approval_sync.sync_approval_terminated(
        db,
        approval,
        code="approval_expired",
        message="审批已过期，业务申请已取消",
    )
    # 过期由后台扫描触发，没有自然人操作者。
    await audit_service.record_audit(
        db,
        tenant_id=approval.tenant_id,
        actor_id=None,
        action=audit_service.APPROVAL_EXPIRED,
        resource_type="approval",
        resource_id=approval.id,
        run_id=approval.run_id,
        result=AuditResult.FAILURE,
        before_snapshot={"status": ApprovalStatus.PENDING},
        after_snapshot={
            "status": approval.status,
            "decision": approval.decision,
            "business_type": approval.business_type,
            "business_id": (
                str(approval.business_id) if approval.business_id else None
            ),
        },
        metadata={"source": "expiry_scanner"},
    )

    if (
        run is not None
        and run.status
        in (AgentRunStatus.WAITING_APPROVAL, AgentRunStatus.RECOVERING)
        and run.attempt == approval.attempt
    ):
        # 恢复中的 Run 也在这里收尾：审批过期后不允许继续从 Checkpoint 执行，
        # 同时取消它的崩溃恢复任务。
        await recovery_task_service.cancel_tasks_for_run(db, run.id)
        run.status = AgentRunStatus.FAILED
        run.error = APPROVAL_TIMEOUT_ERROR
        run.finished_at = now
        run.deadline_at = None
        await record_status_event(
            db,
            run.id,
            status=AgentRunStatus.FAILED,
            attempt=run.attempt,
            error=APPROVAL_TIMEOUT_ERROR,
        )


async def approve(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    approver_id: UUID,
    approval_id: UUID,
) -> Approval:
    """批准审批单：更新状态、创建恢复任务、写事件，然后统一提交。

    重复批准同一审批单是幂等的；已拒绝/过期/撤销时返回 409。
    """

    run, approval = await _lock_run_and_approval(db, tenant_id, approval_id)

    if approval.status == ApprovalStatus.APPROVED:
        return approval
    if approval.status != ApprovalStatus.PENDING:
        raise ApprovalConflict("只有待审批的审批单可以批准。")

    # 审批过期后即使后台扫描还没跑到，也不能再被批准：
    # 在同一个事务里完成 EXPIRED 流转并写事件，然后返回 409。
    if await _is_expired(db, approval):
        await _expire_locked_approval(db, approval, run)
        await db.commit()
        raise ApprovalConflict("审批单已过期，不能批准。")

    _ensure_can_decide(run, approval, approver_id)

    now = await db.scalar(select(func.clock_timestamp()))
    approval.status = ApprovalStatus.APPROVED
    approval.decision = ApprovalDecision.APPROVED
    approval.decided_by = approver_id
    approval.decided_at = now
    approval.rejection_reason = None

    await audit_service.record_audit(
        db,
        tenant_id=approval.tenant_id,
        actor_id=approver_id,
        action=audit_service.APPROVAL_APPROVED,
        resource_type="approval",
        resource_id=approval.id,
        run_id=approval.run_id,
        result=AuditResult.SUCCESS,
        before_snapshot={"status": ApprovalStatus.PENDING},
        after_snapshot={
            "status": approval.status,
            "decision": approval.decision,
            "decided_by": str(approver_id),
            "business_type": approval.business_type,
            "business_id": (
                str(approval.business_id) if approval.business_id else None
            ),
        },
    )

    if _is_business_approval(approval):
        # 业务审批不恢复 Agent Run：把原业务单据交回售后 Worker。
        await after_sales_approval_sync.sync_approval_granted(db, approval)
        await db.commit()
        await db.refresh(approval)
        return approval

    await _create_recovery_task(db, approval, run)
    await record_approval_event(
        db,
        approval.run_id,
        event_type=RunEventType.APPROVAL_RESOLVED,
        attempt=approval.attempt,
        approval_id=approval.id,
    )
    await db.commit()
    await db.refresh(approval)
    return approval


async def reject(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    approver_id: UUID,
    approval_id: UUID,
    reason: str | None,
) -> Approval:
    """拒绝审批单。拒绝同样会创建恢复任务，让 Graph 走拒绝分支后正常收尾。"""

    run, approval = await _lock_run_and_approval(db, tenant_id, approval_id)

    if approval.status == ApprovalStatus.REJECTED:
        return approval
    if approval.status != ApprovalStatus.PENDING:
        raise ApprovalConflict("只有待审批的审批单可以拒绝。")

    # 过期与批准一样在决策时校验，避免过期单被拒绝成功。
    if await _is_expired(db, approval):
        await _expire_locked_approval(db, approval, run)
        await db.commit()
        raise ApprovalConflict("审批单已过期，不能拒绝。")

    _ensure_can_decide(run, approval, approver_id)

    now = await db.scalar(select(func.clock_timestamp()))
    approval.status = ApprovalStatus.REJECTED
    approval.decision = ApprovalDecision.REJECTED
    approval.decided_by = approver_id
    approval.decided_at = now
    approval.rejection_reason = reason

    await audit_service.record_audit(
        db,
        tenant_id=approval.tenant_id,
        actor_id=approver_id,
        action=audit_service.APPROVAL_REJECTED,
        resource_type="approval",
        resource_id=approval.id,
        run_id=approval.run_id,
        result=AuditResult.SUCCESS,
        before_snapshot={"status": ApprovalStatus.PENDING},
        after_snapshot={
            "status": approval.status,
            "decision": approval.decision,
            "decided_by": str(approver_id),
            # 拒绝原因属于自由文本，交给审计 Service 做 PII 脱敏与截断。
            "rejection_reason": reason,
            "business_type": approval.business_type,
            "business_id": (
                str(approval.business_id) if approval.business_id else None
            ),
        },
    )

    if not _is_business_approval(approval):
        await _create_recovery_task(db, approval, run)
    # 审批拒绝即刻同步业务单据，避免 Run 无法恢复时留下悬挂的待处理退款。
    await after_sales_approval_sync.sync_approval_terminated(
        db,
        approval,
        code="approval_rejected",
        message="审批未通过，业务申请已取消",
    )
    if not _is_business_approval(approval):
        await record_approval_event(
            db,
            approval.run_id,
            event_type=RunEventType.APPROVAL_RESOLVED,
            attempt=approval.attempt,
            approval_id=approval.id,
        )
    await db.commit()
    await db.refresh(approval)
    return approval


async def cancel(
    db: AsyncSession, *, tenant_id: UUID, actor_id: UUID, approval_id: UUID
) -> Approval:
    """撤销待审批的审批单，并同时取消等待中的 Run。

    撤销后不会创建恢复任务；同一个事务里把该 Run 剩余的审批与恢复任务
    一并收尾，避免留下悬空记录。
    """

    run, approval = await _lock_run_and_approval(db, tenant_id, approval_id)

    if approval.status == ApprovalStatus.CANCELLED:
        return approval
    if approval.status != ApprovalStatus.PENDING:
        raise ApprovalConflict("只有待审批的审批单可以撤销。")

    now = await db.scalar(select(func.clock_timestamp()))
    approval.status = ApprovalStatus.CANCELLED
    approval.decision = ApprovalDecision.CANCELLED
    approval.decided_at = now

    await audit_service.record_audit(
        db,
        tenant_id=approval.tenant_id,
        actor_id=actor_id,
        action=audit_service.APPROVAL_CANCELLED,
        resource_type="approval",
        resource_id=approval.id,
        run_id=approval.run_id,
        result=AuditResult.SUCCESS,
        before_snapshot={"status": ApprovalStatus.PENDING},
        after_snapshot={
            "status": approval.status,
            "decision": approval.decision,
            "business_type": approval.business_type,
            "business_id": (
                str(approval.business_id) if approval.business_id else None
            ),
        },
    )
    if approval.run_id is not None:
        await record_approval_event(
            db,
            approval.run_id,
            event_type=RunEventType.APPROVAL_CANCELLED,
            attempt=approval.attempt,
            approval_id=approval.id,
        )

    await recovery_task_service.cancel_tasks_for_approval(db, approval.id)
    await after_sales_approval_sync.sync_approval_terminated(
        db,
        approval,
        code="approval_cancelled",
        message="审批已撤销，业务申请已取消",
    )

    if run is not None and run.status in (
        AgentRunStatus.RUNNING,
        AgentRunStatus.RECOVERING,
        AgentRunStatus.WAITING_APPROVAL,
    ):
        # 该 Run 还有其他待审批单：一并撤销，避免 Run 被取消后仍显示待办。
        others = (
            await db.scalars(
                select(Approval)
                .where(
                    Approval.run_id == run.id,
                    Approval.status == ApprovalStatus.PENDING,
                    Approval.id != approval.id,
                )
                .with_for_update()
            )
        ).all()
        for other in others:
            other.status = ApprovalStatus.CANCELLED
            other.decision = ApprovalDecision.CANCELLED
            other.decided_at = now
            await record_approval_event(
                db,
                run.id,
                event_type=RunEventType.APPROVAL_CANCELLED,
                attempt=other.attempt,
                approval_id=other.id,
            )
            # 撤销 Run 时被一并撤销的审批同样要进统一审计。
            await audit_service.record_audit(
                db,
                tenant_id=other.tenant_id,
                actor_id=actor_id,
                action=audit_service.APPROVAL_CANCELLED,
                resource_type="approval",
                resource_id=other.id,
                run_id=other.run_id,
                result=AuditResult.SUCCESS,
                before_snapshot={"status": ApprovalStatus.PENDING},
                after_snapshot={
                    "status": other.status,
                    "decision": other.decision,
                },
                metadata={"source": "run_cancelled"},
            )
            await after_sales_approval_sync.sync_approval_terminated(
                db,
                other,
                code="approval_cancelled",
                message="审批已撤销，业务申请已取消",
            )
        await recovery_task_service.cancel_tasks_for_run(db, run.id)
        run.status = AgentRunStatus.CANCELLED
        run.finished_at = now
        run.deadline_at = None
        # 撤销审批后旧 Worker 也不能继续写回结果或业务副作用。
        run.execution_token = run.execution_token + 1
        await record_status_event(
            db, run.id, status=AgentRunStatus.CANCELLED, attempt=run.attempt
        )

    await db.commit()
    await db.refresh(approval)
    return approval


async def expire_approvals(db: AsyncSession, *, limit: int = 100) -> int:
    """把超过 expires_at 的待审批单标记为过期，并终止等待中的 Run。

    由 Worker 周期调用，事务由调用方提交。返回本轮处理的数量。
    """

    candidate_ids = (
        await db.scalars(
            select(Approval.id)
            .where(
                Approval.status == ApprovalStatus.PENDING,
                Approval.expires_at <= func.clock_timestamp(),
            )
            .order_by(Approval.expires_at)
            .limit(limit)
        )
    ).all()

    expired_count = 0
    for approval_id in candidate_ids:
        run_id = await db.scalar(
            select(Approval.run_id).where(Approval.id == approval_id)
        )
        run = None
        if run_id is not None:
            run = await db.scalar(
                select(AgentRun)
                .where(AgentRun.id == run_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        approval = await db.scalar(
            select(Approval)
            .where(Approval.id == approval_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if approval is None or approval.status != ApprovalStatus.PENDING:
            continue

        now = await db.scalar(select(func.clock_timestamp()))
        if approval.expires_at > now:
            continue

        await _expire_locked_approval(db, approval, run)
        expired_count += 1

    return expired_count


__all__ = [
    "ApprovalConflict",
    "ApprovalForbidden",
    "ApprovalNotFound",
    "approve",
    "cancel",
    "create_pending_approval",
    "expire_approvals",
    "get_approval",
    "get_approval_for_tool_call",
    "list_approvals",
    "reject",
]
