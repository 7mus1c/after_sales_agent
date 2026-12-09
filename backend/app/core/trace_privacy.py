"""LangSmith Trace 隐私脱敏：客户端侧白名单，在上传前统一生效。

策略是「白名单 + 类型校验」，不是按字段名做黑名单过滤：

- 只保留明确允许的诊断字段（业务标识、计数、枚举、模型用量）；
- 任何未列入白名单的输入 / 输出 / 元数据一律丢弃，即使字段名看起来无害；
- 白名单字段的值还要通过类型与格式校验，防止「result」这类字段夹带客户正文。

安装方式使用 LangSmith 官方 ``Client(anonymizer=...)``：SDK 在
``Client.create_run`` / ``Client.update_run`` 内、真正 HTTP 发送之前调用该函数，
因此根 Run、Supervisor、Subagent、Model、Tool、Aggregation 全部覆盖，
不存在「只脱敏根节点」的缺口。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

import langsmith as ls

MAX_DEPTH = 8
MAX_ITEMS = 50

# 错误文本可能包含堆栈、请求体或密钥，统一替换为固定文案。
REDACTED_ERROR = "Trace error redacted by privacy policy"

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/\-]{1,120}$")

_STATUS_VALUES = frozenset(
    {
        "succeeded",
        "failed",
        "partial",
        "pending",
        "running",
        "completed",
        "error",
        "queued",
        "cancelled",
        "timeout",
    }
)
_ARCHITECTURE_VALUES = frozenset({"single_agent", "multi_agent"})

# token / 成本类字段：只保留数字结构，字符串一律丢弃。
_USAGE_KEYS = frozenset(
    {
        "usage_metadata",
        "token_usage",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "input_token_details",
        "output_token_details",
        "input_cost",
        "output_cost",
        "total_cost",
    }
)

# 数值型诊断字段：只接受 int/float（bool 不算）。
_NUMERIC_KEYS = frozenset(
    {
        "agent_attempt",
        "message_length",
        "message_count",
        "handoff_count",
        "evidence_valid",
        "evidence_rejected",
        "valid_count",
        "rejected_count",
        "ls_temperature",
        "ls_max_tokens",
    }
)

# 布尔型诊断字段。
_BOOL_KEYS = frozenset(
    {
        "success",
        "draft_present",
        "resume",
        "continue_from_checkpoint",
    }
)

# 标识 / 名称类字段：值必须通过 ASCII 标识符校验，避免夹带客户正文。
_IDENTIFIER_KEYS = frozenset(
    {
        "agent_run_id",
        "agent_name",
        "agent_component",
        "architecture",
        "protocol_version",
        "triage_protocol_version",
        "prompt_version",
        "model",
        "task_id",
        "ls_model_name",
        "ls_provider",
        "ls_integration",
        "langgraph_node",
        "langgraph_step",
    }
)

_HANDOFF_KEYS = frozenset({"task_id", "agent_name", "status"})

# 所有允许出现的键（inputs / outputs / metadata 共用同一份白名单）。
SAFE_KEYS = frozenset().union(
    _USAGE_KEYS,
    _NUMERIC_KEYS,
    _BOOL_KEYS,
    _IDENTIFIER_KEYS,
    {"status", "triage_status", "complaint_triage_status", "task_ids", "handoffs"},
)

_DROP = object()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _clean_identifier(value: Any) -> Any:
    if isinstance(value, str) and _IDENTIFIER_RE.match(value):
        return value
    return _DROP


def _pseudonymize_task_id(value: str) -> str:
    """task_id 可能由业务 ID 拼成（如订单号），上传前统一替换为稳定假名。

    同一 Trace 内相同 task_id 得到相同假名，仍可用于对齐父子节点与交接，
    但无法从 LangSmith 反推出订单号等业务标识。
    """

    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    return f"task-{digest}"


def _clean_task_id(value: Any) -> Any:
    if isinstance(value, str) and _IDENTIFIER_RE.match(value):
        return _pseudonymize_task_id(value)
    return _DROP


def _clean_status(value: Any) -> Any:
    if isinstance(value, str) and value in _STATUS_VALUES:
        return value
    return _DROP


def _clean_architecture(value: Any) -> Any:
    if isinstance(value, str) and value in _ARCHITECTURE_VALUES:
        return value
    return _DROP


def _numeric_tree(value: Any, depth: int = 0) -> Any:
    """只保留数字结构（token 用量等），任何字符串 / 其他类型都丢弃。"""

    if depth > MAX_DEPTH:
        return _DROP
    if _is_number(value):
        return value
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in list(value.items())[:MAX_ITEMS]:
            if not isinstance(key, str) or not _IDENTIFIER_RE.match(key):
                continue
            nested = _numeric_tree(item, depth + 1)
            if nested is not _DROP:
                cleaned[key] = nested
        return cleaned
    if isinstance(value, list):
        cleaned_list = []
        for item in value[:MAX_ITEMS]:
            nested = _numeric_tree(item, depth + 1)
            if nested is not _DROP:
                cleaned_list.append(nested)
        return cleaned_list
    return _DROP


def _clean_task_ids(value: Any) -> Any:
    if not isinstance(value, list):
        return _DROP
    return [
        cleaned
        for item in value[:MAX_ITEMS]
        if (cleaned := _clean_task_id(item)) is not _DROP
    ]


def _clean_handoffs(value: Any) -> Any:
    if not isinstance(value, list):
        return _DROP
    cleaned = []
    for item in value[:MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {}
        for key in _HANDOFF_KEYS:
            if key not in item:
                continue
            if key == "status":
                candidate = _clean_status(item[key])
            elif key == "task_id":
                candidate = _clean_task_id(item[key])
            else:
                candidate = _clean_identifier(item[key])
            if candidate is not _DROP:
                entry[key] = candidate
        if entry:
            cleaned.append(entry)
    return cleaned


def _clean_value(key: str, value: Any) -> Any:
    if key in _USAGE_KEYS:
        return _numeric_tree(value)
    if key in _NUMERIC_KEYS:
        return value if _is_number(value) else _DROP
    if key in _BOOL_KEYS:
        return value if isinstance(value, bool) else _DROP
    if key == "architecture":
        return _clean_architecture(value)
    if key in {"status", "triage_status", "complaint_triage_status"}:
        return _clean_status(value)
    if key == "task_id":
        return _clean_task_id(value)
    if key == "task_ids":
        return _clean_task_ids(value)
    if key == "handoffs":
        return _clean_handoffs(value)
    if key in _IDENTIFIER_KEYS:
        return _clean_identifier(value)
    return _DROP


def _collect(data: Any, output: dict[str, Any], depth: int) -> None:
    if depth > MAX_DEPTH:
        return
    if isinstance(data, dict):
        for key, value in list(data.items())[:MAX_ITEMS]:
            if not isinstance(key, str):
                continue
            if key in SAFE_KEYS:
                if key in output:
                    continue
                cleaned = _clean_value(key, value)
                if cleaned is not _DROP:
                    output[key] = cleaned
            elif isinstance(value, (dict, list)):
                _collect(value, output, depth + 1)
    elif isinstance(data, list):
        for item in data[:MAX_ITEMS]:
            _collect(item, output, depth + 1)


def sanitize_trace_payload(payload: Any) -> Any:
    """LangSmith ``anonymizer`` 入口：发送前把 Run 载荷裁剪为安全白名单。

    入参可能是 inputs、outputs、metadata，或 ``{"error": "..."}``；
    出参保持 dict，避免 SDK 在发送阶段再遇到不可序列化对象。
    """

    if not isinstance(payload, dict):
        return {}
    if set(payload.keys()) == {"error"}:
        return {"error": REDACTED_ERROR}
    output: dict[str, Any] = {}
    _collect(payload, output, 0)
    return output


# 官方 anonymizer 覆盖 inputs / outputs / metadata / error，但不覆盖下列字段：
# - serialized：自定义 Runnable 可能把业务对象序列化进去；
# - attachments：可能携带文件内容；
# - events：事件载荷不由 anonymizer 处理；
# - authorization / cookie：请求级凭证，不应出现在 Trace 载荷里。
_SENSITIVE_RUN_KWARGS = frozenset(
    {"serialized", "attachments", "events", "authorization", "cookie"}
)


class PrivacyClient(ls.Client):
    """在官方 anonymizer 之上，丢弃 SDK 不会脱敏的载荷字段。

    只裁剪字段，不改变 Run 结构、名称、时间戳与父子关系；所有 ingest 仍然
    走 LangSmith 官方 Client 实现。
    """

    def create_run(self, *args: Any, **kwargs: Any) -> None:
        for key in _SENSITIVE_RUN_KWARGS:
            kwargs.pop(key, None)
        return super().create_run(*args, **kwargs)

    def update_run(self, *args: Any, **kwargs: Any) -> None:
        for key in _SENSITIVE_RUN_KWARGS:
            kwargs.pop(key, None)
        return super().update_run(*args, **kwargs)
