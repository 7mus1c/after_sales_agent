"""轨迹详情的安全摘要与脱敏（严格字段白名单）。

工具输入、工具输出与审批快照都来自 JSONB。轨迹控制台采取「默认拒绝」策略：

- 只有白名单内的字段才允许展示，未知字段直接隐藏并计入 ``hidden_fields``；
- 每个白名单字段都有明确的展示策略（标识符 / 短标签 / 自由文本 / 数值 / 时间）；
- 自由文本有长度上限，并统一做个人信息（手机号、邮箱、身份证、银行卡、地址）脱敏；
- 敏感字段名（password、token、api_key、phone、address…）一律替换为 ``***``；
- 记录脱敏字段数、隐藏字段数与截断状态，前端据此提示，但绝不返回原始 JSONB；
- 本模块只读，不修改 ToolExecution / Approval 的原始快照。
"""

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

# 字段级展示策略：不同策略对应不同的长度上限与格式化方式。
class FieldPolicy(StrEnum):
    IDENTIFIER = "identifier"
    LABEL = "label"
    FREE_TEXT = "free_text"
    NUMBER = "number"
    TIMESTAMP = "timestamp"


# 每个策略允许返回的最大字符数；自由文本不做「整段返回」。
MAX_LENGTH: dict[FieldPolicy, int] = {
    FieldPolicy.IDENTIFIER: 80,
    FieldPolicy.LABEL: 120,
    FieldPolicy.FREE_TEXT: 160,
    FieldPolicy.NUMBER: 40,
    FieldPolicy.TIMESTAMP: 40,
}

MAX_DEPTH = 3
MAX_KEYS = 20
MAX_ITEMS = 5
MAX_TOTAL_LENGTH = 4000

REDACTED_VALUE = "***"

# 敏感字段名：优先级高于白名单，命中即脱敏，避免通过改名嵌套绕过。
SENSITIVE_KEY_RE = re.compile(
    r"(pass(word)?|secret|token|api[-_]?key|authorization|cookie|credential|"
    r"private[-_]?key|session|access[-_]?key|"
    r"phone|mobile|tel|email|e[-_]?mail|id[-_]?card|identity|bank|card[-_]?no|"
    r"address|contact)",
    re.IGNORECASE,
)

# 个人信息脱敏规则：证件与银行卡优先于手机号，避免被更短规则截断。
#
# 数字边界统一用 ``(?<!\d)`` / ``(?!\d)``，不用 ``\b``：Python 正则默认按
# Unicode 处理 ``\w``，中文也属于单词字符，中文紧邻数字（如「联系电话138…」）
# 之间不存在单词边界，``\b`` 会直接漏配。前后都断言「不是数字」既能覆盖中文、
# 空格、标点包围的场景，也能保证不会从更长的数字串中间截取局部做脱敏。
_PII_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "***@***"),
    # 身份证：18 位，末位可为 X，前后都不得是数字。
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "******"),
    # 银行卡：16-19 位纯数字，前后都不得是数字。
    (re.compile(r"(?<!\d)\d{16,19}(?!\d)"), "****"),
    # 手机号：11 位，前后都不得是数字。
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "1**********"),
    (
        re.compile(r"(地址|住址|收件地址|收货地址)\s*[:：]?\s*[^\n，。;；,]{2,60}"),
        r"\1：***",
    ),
)

# 允许展开的结构字段（其内部字段仍逐个走白名单）。
CONTAINER_FIELDS = frozenset(
    {
        "ticket",
        "order",
        "logistics",
        "refund",
        "exchange",
        "complaint",
        "items",
        "results",
        "citations",
        "arguments",
        "business_snapshot",
        "payload",
        "events",
        "data",
    }
)

# 白名单：字段名 -> 展示策略。任何未列出的字段默认隐藏。
FIELD_POLICIES: dict[str, FieldPolicy] = {
    # 标识符与枚举
    "id": FieldPolicy.IDENTIFIER,
    "ticket_id": FieldPolicy.IDENTIFIER,
    "order_id": FieldPolicy.IDENTIFIER,
    "refund_id": FieldPolicy.IDENTIFIER,
    "exchange_id": FieldPolicy.IDENTIFIER,
    "complaint_id": FieldPolicy.IDENTIFIER,
    "document_id": FieldPolicy.IDENTIFIER,
    "version_id": FieldPolicy.IDENTIFIER,
    "document_version_id": FieldPolicy.IDENTIFIER,
    "chunk_id": FieldPolicy.IDENTIFIER,
    "citation_id": FieldPolicy.IDENTIFIER,
    "approval_id": FieldPolicy.IDENTIFIER,
    "external_operation_id": FieldPolicy.IDENTIFIER,
    "inventory_reservation_id": FieldPolicy.IDENTIFIER,
    "customer_id": FieldPolicy.IDENTIFIER,
    "assignee_id": FieldPolicy.IDENTIFIER,
    "requested_by": FieldPolicy.IDENTIFIER,
    "decided_by": FieldPolicy.IDENTIFIER,
    "tool_call_id": FieldPolicy.IDENTIFIER,
    "tool_id": FieldPolicy.IDENTIFIER,
    "tool_name": FieldPolicy.IDENTIFIER,
    "run_id": FieldPolicy.IDENTIFIER,
    "sku": FieldPolicy.IDENTIFIER,
    "original_sku": FieldPolicy.IDENTIFIER,
    "target_sku": FieldPolicy.IDENTIFIER,
    "original_product_id": FieldPolicy.IDENTIFIER,
    "target_product_id": FieldPolicy.IDENTIFIER,
    "product_id": FieldPolicy.IDENTIFIER,
    "order_no": FieldPolicy.IDENTIFIER,
    "tracking_no": FieldPolicy.IDENTIFIER,
    "carrier": FieldPolicy.IDENTIFIER,
    "currency": FieldPolicy.IDENTIFIER,
    "status": FieldPolicy.IDENTIFIER,
    "priority": FieldPolicy.IDENTIFIER,
    "level": FieldPolicy.IDENTIFIER,
    "new_level": FieldPolicy.IDENTIFIER,
    "new_status": FieldPolicy.IDENTIFIER,
    "error_type": FieldPolicy.IDENTIFIER,
    "status_recognized": FieldPolicy.IDENTIFIER,
    "intent": FieldPolicy.IDENTIFIER,
    "task_status": FieldPolicy.IDENTIFIER,
    "query": FieldPolicy.LABEL,
    # 短标签
    "title": FieldPolicy.LABEL,
    "name": FieldPolicy.LABEL,
    "document_title": FieldPolicy.LABEL,
    "section_title": FieldPolicy.LABEL,
    # 自由文本（截断 + PII 脱敏）
    "description": FieldPolicy.FREE_TEXT,
    "reason": FieldPolicy.FREE_TEXT,
    "error": FieldPolicy.FREE_TEXT,
    "message": FieldPolicy.FREE_TEXT,
    "content": FieldPolicy.FREE_TEXT,
    "excerpt": FieldPolicy.FREE_TEXT,
    "raw_status": FieldPolicy.FREE_TEXT,
    "last_error": FieldPolicy.FREE_TEXT,
    # 数值
    "amount": FieldPolicy.NUMBER,
    "total_amount": FieldPolicy.NUMBER,
    "refunded_amount": FieldPolicy.NUMBER,
    "unit_price": FieldPolicy.NUMBER,
    "quantity": FieldPolicy.NUMBER,
    "page": FieldPolicy.NUMBER,
    "page_size": FieldPolicy.NUMBER,
    "total": FieldPolicy.NUMBER,
    "count": FieldPolicy.NUMBER,
    "score": FieldPolicy.NUMBER,
    "version": FieldPolicy.NUMBER,
    "business_version": FieldPolicy.NUMBER,
    "chunk_index": FieldPolicy.NUMBER,
    "hit_count": FieldPolicy.NUMBER,
    "success": FieldPolicy.NUMBER,
    "attempt": FieldPolicy.NUMBER,
    "seq": FieldPolicy.NUMBER,
    "step": FieldPolicy.NUMBER,
    # 时间
    "created_at": FieldPolicy.TIMESTAMP,
    "updated_at": FieldPolicy.TIMESTAMP,
    "started_at": FieldPolicy.TIMESTAMP,
    "finished_at": FieldPolicy.TIMESTAMP,
    "decided_at": FieldPolicy.TIMESTAMP,
    "expires_at": FieldPolicy.TIMESTAMP,
    "ts": FieldPolicy.TIMESTAMP,
    "time": FieldPolicy.TIMESTAMP,
}


@dataclass(frozen=True)
class SanitizedPayload:
    """一次快照脱敏的结果。preview 为 None 表示没有可展示内容。"""

    preview: Any
    redacted_fields: int
    truncated: bool
    hidden_fields: int = 0

    def as_dict(self) -> dict:
        return {
            "preview": self.preview,
            "redacted_fields": self.redacted_fields,
            "truncated": self.truncated,
            "hidden_fields": self.hidden_fields,
        }


def _mask_pii(text: str) -> tuple[str, int]:
    """对自由文本中的个人信息做替换，返回（脱敏后文本, 命中次数）。"""

    redacted = 0
    for pattern, replacement in _PII_PATTERNS:
        text, count = pattern.subn(replacement, text)
        redacted += count
    return text, redacted


def _truncate(text: str, policy: FieldPolicy) -> tuple[str, bool]:
    limit = MAX_LENGTH[policy]
    if len(text) > limit:
        return text[:limit] + "…", True
    return text, False


def _sanitize_scalar(
    value: Any, policy: FieldPolicy
) -> tuple[Any, int, bool]:
    """按策略处理标量；所有字符串都会做 PII 脱敏。"""

    if policy is FieldPolicy.NUMBER:
        if isinstance(value, bool):
            return value, 0, False
        if isinstance(value, (int, float)):
            return value, 0, False
        text = str(value)[: MAX_LENGTH[FieldPolicy.NUMBER]]
        return text, 0, len(str(value)) > len(text)

    if policy is FieldPolicy.TIMESTAMP:
        if isinstance(value, str):
            text, truncated = _truncate(value, policy)
            return text, 0, truncated
        text = str(value)
        return text, 0, True

    if value is None or isinstance(value, bool):
        return value, 0, False
    if isinstance(value, (dict, list, tuple)):
        # 白名单字段但结构异常：降级为提示，避免把未知结构整体带出。
        return "（结构不符合预期，已隐藏）", 0, True

    text = value if isinstance(value, str) else str(value)
    masked, redacted = _mask_pii(text)
    truncated_text, truncated = _truncate(masked, policy)
    return truncated_text, redacted, truncated


def sanitize_value(value: Any) -> SanitizedPayload:
    """按严格白名单生成安全摘要。

    - 未知字段：不进入 preview，计入 hidden_fields；
    - 敏感字段名：替换为 ``***``；
    - 自由文本：PII 脱敏 + 截断；
    - 容器字段递归处理，层级/条数/总长度均有上限。
    """

    redacted = 0
    hidden = 0
    truncated = False

    def walk(item: Any, depth: int, policy: FieldPolicy = FieldPolicy.LABEL) -> Any:
        nonlocal redacted, hidden, truncated
        if depth > MAX_DEPTH:
            truncated = True
            return "…"
        if isinstance(item, dict):
            preview: dict[str, Any] = {}
            for index, (key, raw) in enumerate(item.items()):
                if index >= MAX_KEYS:
                    truncated = True
                    break
                name = str(key)[:100]
                if SENSITIVE_KEY_RE.search(name):
                    redacted += 1
                    preview[name] = REDACTED_VALUE
                    continue
                if name in CONTAINER_FIELDS:
                    preview[name] = walk(raw, depth + 1)
                    continue
                field_policy = FIELD_POLICIES.get(name)
                if field_policy is None:
                    # 默认拒绝：未在白名单内的字段不展示。
                    hidden += 1
                    continue
                value, masked, was_truncated = _sanitize_scalar(
                    raw, field_policy
                )
                redacted += masked
                truncated = truncated or was_truncated
                preview[name] = value
            if len(item) > MAX_KEYS:
                truncated = True
            return preview
        if isinstance(item, (list, tuple)):
            preview_list = [
                walk(entry, depth + 1, policy) for entry in item[:MAX_ITEMS]
            ]
            if len(item) > MAX_ITEMS:
                truncated = True
            return preview_list
        value, masked, was_truncated = _sanitize_scalar(item, policy)
        redacted += masked
        truncated = truncated or was_truncated
        return value

    preview = walk(value, 0)
    # 总长度兜底：超长时整体降级为提示，绝不返回原始大数据。
    if preview is not None and len(str(preview)) > MAX_TOTAL_LENGTH:
        truncated = True
        preview = "内容过长，已省略"
    return SanitizedPayload(
        preview=preview,
        redacted_fields=redacted,
        truncated=truncated,
        hidden_fields=hidden,
    )


def sanitize_text(
    value: str | None, policy: FieldPolicy = FieldPolicy.FREE_TEXT
) -> SanitizedPayload:
    """审批标题/描述/拒绝原因等自由文本的安全摘要。"""

    if value is None:
        return SanitizedPayload(preview=None, redacted_fields=0, truncated=False)
    masked, redacted = _mask_pii(str(value))
    text, truncated = _truncate(masked, policy)
    return SanitizedPayload(
        preview=text, redacted_fields=redacted, truncated=truncated
    )


def sanitize_arguments(arguments: dict | None) -> SanitizedPayload:
    """工具参数/审批参数快照的摘要入口。"""

    if not isinstance(arguments, dict):
        return SanitizedPayload(preview=None, redacted_fields=0, truncated=False)
    return sanitize_value(arguments)


__all__ = [
    "CONTAINER_FIELDS",
    "FIELD_POLICIES",
    "SENSITIVE_KEY_RE",
    "FieldPolicy",
    "SanitizedPayload",
    "sanitize_arguments",
    "sanitize_text",
    "sanitize_value",
]
