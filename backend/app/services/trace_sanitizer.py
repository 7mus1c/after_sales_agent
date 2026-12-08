"""轨迹详情的安全摘要与脱敏。

工具输入/输出快照、审批参数快照都来自 JSONB，可能包含密钥、超长内容或
嵌套业务数据。轨迹控制台只返回经过本模块处理的摘要：

- 敏感字段名（password、token、secret、api_key、authorization…）直接替换为 "***"；
- 字符串按长度截断、列表与字典限制条目数与层级；
- 记录被脱敏字段数与是否发生截断，前端据此提示「已脱敏/已截断」。

绝不把原始 JSONB 整体返回给前端。
"""

import re
from dataclasses import dataclass
from typing import Any

# 字段名命中任一模式即视为敏感字段。
SENSITIVE_KEY_RE = re.compile(
    r"(pass(word)?|secret|token|api[-_]?key|authorization|cookie|credential|"
    r"private[-_]?key|session[-_]?id|access[-_]?key)",
    re.IGNORECASE,
)

MAX_DEPTH = 3
MAX_KEYS = 20
MAX_ITEMS = 5
MAX_STRING_LENGTH = 200
MAX_TOTAL_LENGTH = 4000

REDACTED_VALUE = "***"


@dataclass(frozen=True)
class SanitizedPayload:
    """一次快照脱敏的结果。preview 为 None 表示没有可展示内容。"""

    preview: Any
    redacted_fields: int
    truncated: bool

    def as_dict(self) -> dict:
        return {
            "preview": self.preview,
            "redacted_fields": self.redacted_fields,
            "truncated": self.truncated,
        }


def _scalar(value: Any) -> tuple[Any, bool]:
    """把非 JSON 标量转成可安全序列化的值。"""

    if value is None or isinstance(value, (bool, int, float)):
        return value, False
    if isinstance(value, str):
        if len(value) > MAX_STRING_LENGTH:
            return value[:MAX_STRING_LENGTH] + "…", True
        return value, False
    text = str(value)
    if len(text) > MAX_STRING_LENGTH:
        text = text[:MAX_STRING_LENGTH] + "…"
    return text, True


def sanitize_value(value: Any) -> SanitizedPayload:
    """按白名单规则生成安全摘要，拒绝超长与敏感内容。"""

    redacted = 0
    truncated = False

    def walk(item: Any, depth: int) -> Any:
        nonlocal redacted, truncated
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
                preview[name] = walk(raw, depth + 1)
            if len(item) > MAX_KEYS:
                truncated = True
            return preview
        if isinstance(item, (list, tuple)):
            preview_list = [walk(entry, depth + 1) for entry in item[:MAX_ITEMS]]
            if len(item) > MAX_ITEMS:
                truncated = True
            return preview_list
        result, was_truncated = _scalar(item)
        truncated = truncated or was_truncated
        return result

    preview = walk(value, 0)
    # 再按总长度兜底：超长时降级为提示，绝不返回原始大数据。
    if preview is not None and len(str(preview)) > MAX_TOTAL_LENGTH:
        truncated = True
        preview = "内容过长，已省略"
    return SanitizedPayload(
        preview=preview, redacted_fields=redacted, truncated=truncated
    )


def sanitize_arguments(arguments: dict | None) -> SanitizedPayload:
    """工具参数/审批参数快照的摘要入口。"""

    if not isinstance(arguments, dict):
        return SanitizedPayload(preview=None, redacted_fields=0, truncated=False)
    return sanitize_value(arguments)


__all__ = [
    "SENSITIVE_KEY_RE",
    "SanitizedPayload",
    "sanitize_arguments",
    "sanitize_value",
]
