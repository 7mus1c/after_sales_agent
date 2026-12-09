"""统一业务审计 Service。

三条硬约束：
1. 只追加：这里只提供 record / list / get，没有 update 与 delete；
2. 同事务：record_audit 不 commit，直接写在调用方事务里，写失败会连带
   回滚业务变更，不会出现「业务成功但审计缺失」；
3. 快照白名单：只接受状态、金额、关联 ID 这类安全摘要，超长文本截断，
   不接受的类型直接丢弃，避免把客户个人信息或凭证写进审计。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run import AgentRun
from app.models.audit_log import AuditLog, AuditResult
from app.services.trace_sanitizer import sanitize_text

# 独立审计查询权限，与工单 / 审批权限分离。
READ_PERMISSION = "audit:read"

# 常用操作类型：集中定义，避免各业务服务手写字符串出现拼写漂移。
REFUND_CREATED = "refund.created"
REFUND_CANCELLED = "refund.cancelled"
REFUND_SUCCEEDED = "refund.succeeded"
REFUND_FAILED = "refund.failed"
REFUND_UNKNOWN = "refund.unknown"
REFUND_RECONCILED = "refund.reconciled"

APPROVAL_REQUESTED = "approval.requested"
APPROVAL_APPROVED = "approval.approved"
APPROVAL_REJECTED = "approval.rejected"
APPROVAL_CANCELLED = "approval.cancelled"
APPROVAL_EXPIRED = "approval.expired"

TICKET_CREATED = "ticket.created"
TICKET_UPDATED = "ticket.updated"
TICKET_ASSIGNED = "ticket.assigned"
TICKET_STATUS_CHANGED = "ticket.status_changed"
TICKET_DELETED = "ticket.deleted"

TOOL_EXECUTED = "tool.executed"

# 快照与附加信息的体积上限：审计是摘要，不是业务对象的完整副本。
_MAX_KEYS = 20
_MAX_TEXT = 200
_MAX_LIST_ITEMS = 20
# 快照最大嵌套深度：超过的子树整体丢弃，避免用深结构绕过清洗。
_MAX_DEPTH = 4
_MAX_ACTION_LENGTH = 100
_MAX_RESOURCE_TYPE_LENGTH = 50

# 键名命中这些片段的字段一律不写入审计，避免凭证类数据混进摘要。
_SENSITIVE_KEY_MARKERS = (
    "password",
    "passwd",
    "token",
    "secret",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "card_no",
    "id_card",
)


def _is_sensitive_key(key: str) -> bool:
    """判断字段名是否属于凭证 / 密钥类，命中就直接丢弃。"""

    lowered = key.lower()
    return any(marker in lowered for marker in _SENSITIVE_KEY_MARKERS)


def _clean_text(value: str) -> str:
    """复用现有脱敏规则（PII 替换 + 截断），再收口到审计允许的长度。"""

    preview = sanitize_text(value).preview
    text = preview if isinstance(preview, str) else str(value)
    return text[:_MAX_TEXT]


# 用一个独立哨兵表示「这个值不安全 / 不支持，整段丢弃」，
# 与合法的 None 区分开，避免把丢弃误当成业务上的空值。
_DROP = object()


def _clean_value(value: Any, *, depth: int) -> Any:
    """递归清洗任意层级的快照值。

    规则：
    - 字符串一律走 ``sanitize_text``，任何层级都不例外；
    - 每个层级的键名都过敏感词过滤（Token / Password / API Key 等）；
    - 列表里的字典继续递归，绝不用 ``str()`` 兜底；
    - 超过 ``_MAX_DEPTH`` 的子树、未知对象、不可序列化结构直接丢弃。
    """

    if depth > _MAX_DEPTH:
        return _DROP
    # bool 是 int 子类，必须先判断。
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        nested: dict[str, Any] = {}
        for key, item in list(value.items())[:_MAX_KEYS]:
            if not isinstance(key, str) or not key:
                continue
            if _is_sensitive_key(key):
                continue
            cleaned = _clean_value(item, depth=depth + 1)
            if cleaned is not _DROP:
                nested[key] = cleaned
        return nested or _DROP
    if isinstance(value, (list, tuple)):
        items: list[Any] = []
        for item in list(value)[:_MAX_LIST_ITEMS]:
            cleaned = _clean_value(item, depth=depth + 1)
            if cleaned is not _DROP:
                items.append(cleaned)
        return items or _DROP
    if isinstance(value, Decimal):
        # 金额等 Decimal 转字符串，避免 JSONB 序列化丢精度。
        return _clean_text(str(value))
    # 其他自定义对象 / set / bytes 等不支持的结构：安全丢弃。
    return _DROP


def _clean_snapshot(value: Any) -> dict | None:
    """只接受字典快照，其余类型一律丢弃。"""

    if not isinstance(value, dict):
        return None
    cleaned = _clean_value(value, depth=1)
    return cleaned if isinstance(cleaned, dict) else None


async def record_audit(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    action: str,
    resource_type: str,
    actor_id: UUID | None = None,
    resource_id: UUID | None = None,
    run_id: UUID | None = None,
    result: AuditResult | str = AuditResult.SUCCESS,
    before_snapshot: dict | None = None,
    after_snapshot: dict | None = None,
    metadata: dict | None = None,
) -> AuditLog:
    """在调用方事务内追加一条审计记录。

    不在这里 commit：业务写入与审计必须同进同退。flush 会让
    CHECK / 外键约束立即生效，约束失败时异常向上抛出，由调用方回滚。
    """

    if not isinstance(action, str) or not action:
        raise ValueError("审计 action 不能为空")
    if len(action) > _MAX_ACTION_LENGTH:
        raise ValueError("审计 action 过长")
    if not isinstance(resource_type, str) or not resource_type:
        raise ValueError("审计 resource_type 不能为空")
    if len(resource_type) > _MAX_RESOURCE_TYPE_LENGTH:
        raise ValueError("审计 resource_type 过长")
    if isinstance(result, AuditResult):
        result_value = result.value
    elif isinstance(result, str) and result in {item.value for item in AuditResult}:
        result_value = result
    else:
        raise ValueError("审计 result 只允许 success、failure、denied")

    # 外键只能保证 Run 存在，不能保证它属于当前租户。
    # 这里按租户校验一次，调用方传入未验证的 run_id 会被直接拒绝。
    if run_id is not None:
        run_tenant_id = await db.scalar(
            select(AgentRun.tenant_id).where(AgentRun.id == run_id)
        )
        if run_tenant_id is None:
            raise ValueError("关联的 Agent Run 不存在")
        if run_tenant_id != tenant_id:
            raise ValueError("关联的 Agent Run 不属于当前租户")

    row = AuditLog(
        tenant_id=tenant_id,
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        run_id=run_id,
        result=result_value,
        before_snapshot=_clean_snapshot(before_snapshot),
        after_snapshot=_clean_snapshot(after_snapshot),
        audit_metadata=_clean_snapshot(metadata),
    )
    db.add(row)
    await db.flush()
    return row


async def list_audit_logs(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    page: int,
    page_size: int,
    action: str | None = None,
    actor_id: UUID | None = None,
    resource_type: str | None = None,
    resource_id: UUID | None = None,
    run_id: UUID | None = None,
    result: str | None = None,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
) -> tuple[list[AuditLog], int]:
    """按租户分页查询审计，所有过滤条件都在租户范围内叠加。"""

    if page < 1:
        raise ValueError("page 必须大于等于 1")
    if not 1 <= page_size <= 100:
        raise ValueError("page_size 必须在 1 到 100 之间")
    if start_time is not None and end_time is not None and start_time > end_time:
        raise ValueError("开始时间不能晚于结束时间")
    if result is not None and result not in {item.value for item in AuditResult}:
        raise ValueError("result 只允许 success、failure、denied")

    # 租户隔离是必选项：客户端传入的任何过滤条件都不能放宽它。
    conditions = [AuditLog.tenant_id == tenant_id]
    if action is not None:
        conditions.append(AuditLog.action == action)
    if actor_id is not None:
        conditions.append(AuditLog.actor_id == actor_id)
    if resource_type is not None:
        conditions.append(AuditLog.resource_type == resource_type)
    if resource_id is not None:
        conditions.append(AuditLog.resource_id == resource_id)
    if run_id is not None:
        conditions.append(AuditLog.run_id == run_id)
    if result is not None:
        conditions.append(AuditLog.result == result)
    if start_time is not None:
        conditions.append(AuditLog.created_at >= start_time)
    if end_time is not None:
        conditions.append(AuditLog.created_at <= end_time)

    total = await db.scalar(
        select(func.count()).select_from(AuditLog).where(*conditions)
    )
    rows = await db.scalars(
        select(AuditLog)
        .where(*conditions)
        # 时间倒序 + ID 倒序，保证同一时间的分页顺序稳定。
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return list(rows), int(total or 0)


async def get_audit_log(
    db: AsyncSession, *, tenant_id: UUID, audit_id: UUID
) -> AuditLog | None:
    """按租户读取单条审计，跨租户访问返回 None。"""

    return await db.scalar(
        select(AuditLog).where(
            AuditLog.id == audit_id, AuditLog.tenant_id == tenant_id
        )
    )


__all__ = [
    "APPROVAL_APPROVED",
    "APPROVAL_CANCELLED",
    "APPROVAL_EXPIRED",
    "APPROVAL_REJECTED",
    "APPROVAL_REQUESTED",
    "READ_PERMISSION",
    "REFUND_CANCELLED",
    "REFUND_CREATED",
    "REFUND_FAILED",
    "REFUND_RECONCILED",
    "REFUND_SUCCEEDED",
    "REFUND_UNKNOWN",
    "TICKET_ASSIGNED",
    "TICKET_CREATED",
    "TICKET_DELETED",
    "TICKET_STATUS_CHANGED",
    "TICKET_UPDATED",
    "TOOL_EXECUTED",
    "get_audit_log",
    "list_audit_logs",
    "record_audit",
]
