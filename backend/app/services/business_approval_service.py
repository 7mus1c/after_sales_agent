"""业务审批：不依赖 Agent Run，直接关联原售后业务单据。

用途：
1. API 直接创建退款 / 换货时，生成真正可执行的审批入口；
2. 审批快照失效后，为原业务单据生成新版本审批（旧审批立即失效）。

业务审批与工具调用审批共用 approvals 表与审批 API，区别是 run_id /
attempt / tool_call_id 为空，且不再写 RunEvent（没有对应 Run）。
"""

from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.approval import Approval, ApprovalDecision, ApprovalStatus
from app.models.audit_log import AuditResult
from app.models.workflow import BusinessType
from app.services import audit_service, recovery_task_service

BUSINESS_APPROVAL_TYPE = "business"
BUSINESS_APPROVAL_TOOL_NAME = "business_approval"

# 业务审批只允许这两种售后业务。
SUPPORTED_BUSINESS_TYPES = frozenset({BusinessType.REFUND, BusinessType.EXCHANGE})


class BusinessApprovalError(ValueError):
    """业务审批状态或参数不合法。"""


async def get_pending_business_approval(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    business_type: str,
    business_id: UUID,
) -> Approval | None:
    """读取某个业务单据当前待审批的业务审批（最多一条）。"""

    return await db.scalar(
        select(Approval)
        .where(
            Approval.tenant_id == tenant_id,
            Approval.business_type == business_type,
            Approval.business_id == business_id,
            Approval.status == ApprovalStatus.PENDING,
        )
        .order_by(Approval.created_at.desc(), Approval.id.desc())
    )


async def create_business_approval(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    business_type: str,
    business_id: UUID,
    title: str,
    description: str | None,
    snapshot: dict,
    requested_by: UUID,
) -> Approval:
    """创建（或复用）一条业务审批，事务由调用方控制。

    同一业务单据已有待审批记录时直接复用，避免每次消费都生成新审批；
    快照不同则说明业务数据已变化，需要调用方先让旧审批失效。
    """

    if business_type not in SUPPORTED_BUSINESS_TYPES:
        raise BusinessApprovalError(f"不支持的审批业务类型：{business_type}")

    existing = await get_pending_business_approval(
        db,
        tenant_id=tenant_id,
        business_type=business_type,
        business_id=business_id,
    )
    if existing is not None:
        saved = (existing.payload_snapshot or {}).get("business_snapshot")
        if saved == snapshot:
            return existing
        await supersede(db, existing, reason="业务数据已变更，原审批自动失效")

    expires_at = await db.scalar(
        select(func.clock_timestamp())
    ) + timedelta(seconds=settings.AGENT_APPROVAL_TIMEOUT_SECONDS)
    approval = Approval(
        tenant_id=tenant_id,
        run_id=None,
        attempt=None,
        tool_call_id=None,
        tool_name=BUSINESS_APPROVAL_TOOL_NAME,
        business_type=business_type,
        business_id=business_id,
        status=ApprovalStatus.PENDING,
        approval_type=BUSINESS_APPROVAL_TYPE,
        title=title[:200],
        description=description,
        payload_snapshot={
            "business_type": business_type,
            "business_id": str(business_id),
            "business_snapshot": snapshot,
        },
        requested_by=requested_by,
        expires_at=expires_at,
    )
    db.add(approval)
    await db.flush()
    # 业务审批同样进统一审计；run_id 为空，靠 business_type/business_id 关联单据。
    await audit_service.record_audit(
        db,
        tenant_id=tenant_id,
        actor_id=requested_by,
        action=audit_service.APPROVAL_REQUESTED,
        resource_type="approval",
        resource_id=approval.id,
        result=AuditResult.SUCCESS,
        after_snapshot={
            "status": approval.status,
            "approval_type": approval.approval_type,
            "business_type": business_type,
            "business_id": str(business_id),
        },
    )
    return approval


async def supersede(db: AsyncSession, approval: Approval, *, reason: str) -> None:
    """让一条尚未终止的审批立即失效，且不取消业务单据。

    快照失效后的重新审批走这里：旧审批（即使已经批准）不能再授权，
    但业务单据本身要保留，等待新审批。
    """

    if approval.status not in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED):
        return
    now = await db.scalar(select(func.clock_timestamp()))
    approval.status = ApprovalStatus.CANCELLED
    approval.decision = ApprovalDecision.CANCELLED
    approval.decided_at = now
    approval.rejection_reason = reason[:1000]
    # 已批准审批可能已经生成恢复任务，必须同时取消，避免旧任务恢复执行。
    await recovery_task_service.cancel_tasks_for_approval(db, approval.id)
    # 失效一条仍可能生效的审批属于终止动作，必须留痕。
    await audit_service.record_audit(
        db,
        tenant_id=approval.tenant_id,
        actor_id=None,
        action=audit_service.APPROVAL_CANCELLED,
        resource_type="approval",
        resource_id=approval.id,
        run_id=approval.run_id,
        result=AuditResult.SUCCESS,
        after_snapshot={
            "status": approval.status,
            "decision": approval.decision,
            "business_type": approval.business_type,
            "business_id": (
                str(approval.business_id) if approval.business_id else None
            ),
        },
        metadata={"source": "superseded"},
    )
    await db.flush()


async def load_business_approval(
    db: AsyncSession, *, tenant_id: UUID, approval_id: UUID | None
) -> Approval | None:
    """按业务单据记录的 approval_id 读取审批单（跨租户视为不存在）。"""

    if approval_id is None:
        return None
    return await db.scalar(
        select(Approval).where(
            Approval.id == approval_id, Approval.tenant_id == tenant_id
        )
    )
