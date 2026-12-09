"""LangSmith Trace 隐私脱敏：客户端侧「显式结构 + 允许值集合」。

策略不是「字段名看起来安全就保留」，而是：

- inputs / outputs / metadata 只接受一张显式顶层字段表；未知字段直接丢弃；
- 每个允许字段按自己的结构校验：UUID、枚举允许值、数字、布尔、固定结构；
- 不递归扫描任意业务对象去找 SAFE_KEYS；模型 token 用量只从明确定义的
  LangChain 输出路径提取；
- task_id 使用 HMAC-SHA256 假名化，缺少独立密钥时直接丢弃，绝不降级为普通哈希；
- Run 顶层字段 name / run_type / tags / dotted_order 与 extra.runtime 也按白名单
  校验，应用传入的 runtime 一律丢弃，只保留 SDK 注入且结构合规的字段；
- dotted_order 不只看格式，还要求末段 / 父段 UUID 与本次 Run、父 Run 的
  真实 ID 一致，避免「格式合法但承载业务标识」的伪造串通过。

安装方式使用 LangSmith 官方 ``Client(anonymizer=...)``：SDK 在
``Client.create_run`` / ``Client.update_run`` 内、真正 HTTP 发送之前调用该函数，
因此根 Run、Supervisor、Subagent、Model、Tool、Aggregation 全部覆盖，
不存在「只脱敏根节点」的缺口。
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import os
import re
import uuid
from typing import Any

import langsmith as ls

MAX_ITEMS = 50

# 错误文本可能包含堆栈、请求体或密钥，统一替换为固定文案。
REDACTED_ERROR = "Trace error redacted by privacy policy"

# task_id 假名化密钥：独立于 LANGSMITH_API_KEY，不从 Trace 任何字段推导。
TASK_ID_HMAC_ENV = "LANGSMITH_TASK_ID_HMAC_KEY"

# 以下集合是「允许值」，不是字符格式规则。任何集合外的值一律丢弃。
_AGENT_NAME_VALUES = frozenset(
    {
        "ticket_agent",
        "complaint_triage_supervisor",
        "complaint_triage_aggregation",
        "policy_subagent",
        "logistics_subagent",
    }
)
_AGENT_COMPONENT_VALUES = frozenset({"ticket_agent", "complaint_triage"})
_ARCHITECTURE_VALUES = frozenset({"single_agent", "multi_agent"})
_PROTOCOL_VERSION_VALUES = frozenset({"1.0"})
_PROMPT_VERSION_VALUES = frozenset({"8.18-v1"})
_MODEL_VALUES = frozenset({"deepseek-flash", "scripted"})
_LS_PROVIDER_VALUES = frozenset({"deepseek", "scriptedmodel"})
_LS_INTEGRATION_VALUES = frozenset(
    {"langchain_chat_model", "langgraph", "deepagents", "langchain_create_agent"}
)
_LANGGRAPH_NODE_VALUES = frozenset(
    {
        "agent",
        "tools",
        "complete",
        "error",
        "model",
        "PatchToolCallsMiddleware.before_agent",
        "PatchToolCallsMiddleware.after_agent",
        "_ParentNotifierMiddleware.before_agent",
        "_ParentNotifierMiddleware.after_agent",
    }
)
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

# usage 子树里允许出现的键；仍然是显式集合，不用通用 ASCII 规则证明安全。
_USAGE_DETAIL_KEYS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "prompt_tokens",
        "completion_tokens",
        "input_token_details",
        "output_token_details",
        "cache_read",
        "cache_creation",
        "cached_tokens",
        "audio_tokens",
        "reasoning_tokens",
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

# task_id 的结构约束：只允许已知任务前缀；后缀不会被上传，只参与 HMAC。
_TASK_ID_RE = re.compile(
    r"^(?:t-(?:policy|logistics)|(?:policy|logistics|missing)-[A-Za-z0-9_.:/\-]{1,120})$"
)

_HANDOFF_KEYS = frozenset({"task_id", "agent_name", "status"})

# inputs / outputs / metadata 共用的顶层字段表；只在顶层匹配，不向下递归搜索。
SAFE_KEYS = frozenset().union(
    _USAGE_KEYS,
    _NUMERIC_KEYS,
    _BOOL_KEYS,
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
        "status",
        "triage_status",
        "complaint_triage_status",
        "task_ids",
        "handoffs",
    },
)

_DROP = object()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _clean_allowed(value: Any, allowed: frozenset[str]) -> Any:
    """按允许值集合校验，字符串格式正确但不在集合内同样丢弃。"""

    if isinstance(value, str) and value in allowed:
        return value
    return _DROP


def _clean_agent_run_id(value: Any) -> Any:
    """agent_run_id 必须是规范 UUID（允许大小写输入，统一输出小写）。"""

    if not isinstance(value, str):
        return _DROP
    try:
        parsed = uuid.UUID(value)
    except ValueError, AttributeError, TypeError:
        return _DROP
    if str(parsed) != value.lower():
        return _DROP
    return str(parsed)


def _clean_langgraph_step(value: Any) -> Any:
    """图步骤号是非负整数，不接受任何字符串。"""

    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return _DROP


def _hmac_key() -> bytes | None:
    raw = os.environ.get(TASK_ID_HMAC_ENV)
    if not raw:
        return None
    return raw.encode("utf-8")


def _pseudonymize_task_id(value: str, key: bytes) -> str:
    """HMAC-SHA256 假名：相同密钥 + 相同 task_id 稳定，不同密钥互不相同。"""

    digest = hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"task-{digest}"


def _clean_task_id(value: Any) -> Any:
    # 没有独立密钥时 fail-closed：宁可丢掉 task_id，也不退化成普通哈希。
    if not isinstance(value, str) or not _TASK_ID_RE.fullmatch(value):
        return _DROP
    key = _hmac_key()
    if key is None:
        return _DROP
    return _pseudonymize_task_id(value, key)


def _clean_status(value: Any) -> Any:
    return _clean_allowed(value, _STATUS_VALUES)


def _numeric_tree(value: Any, depth: int = 0) -> Any:
    """只保留 token 数字结构；键也必须来自 usage 允许集合。"""

    if depth > MAX_ITEMS:
        return _DROP
    if _is_number(value):
        return value
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in list(value.items())[:MAX_ITEMS]:
            if not isinstance(key, str) or key not in _USAGE_DETAIL_KEYS:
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
    cleaned = [
        item for raw in value[:MAX_ITEMS] if (item := _clean_task_id(raw)) is not _DROP
    ]
    return cleaned or _DROP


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
                candidate = _clean_allowed(item[key], _AGENT_NAME_VALUES)
            if candidate is not _DROP:
                entry[key] = candidate
        if entry:
            cleaned.append(entry)
    return cleaned or _DROP


def _clean_value(key: str, value: Any) -> Any:
    """每个字段使用自己的校验器；不存在通用标识符通道。"""

    if key in _USAGE_KEYS:
        return _numeric_tree(value)
    if key in _NUMERIC_KEYS:
        return value if _is_number(value) else _DROP
    if key in _BOOL_KEYS:
        return value if isinstance(value, bool) else _DROP
    if key == "agent_run_id":
        return _clean_agent_run_id(value)
    if key == "agent_name":
        return _clean_allowed(value, _AGENT_NAME_VALUES)
    if key == "agent_component":
        return _clean_allowed(value, _AGENT_COMPONENT_VALUES)
    if key == "architecture":
        return _clean_allowed(value, _ARCHITECTURE_VALUES)
    if key in {"protocol_version", "triage_protocol_version"}:
        return _clean_allowed(value, _PROTOCOL_VERSION_VALUES)
    if key == "prompt_version":
        return _clean_allowed(value, _PROMPT_VERSION_VALUES)
    if key in {"model", "ls_model_name"}:
        return _clean_allowed(value, _MODEL_VALUES)
    if key == "ls_provider":
        return _clean_allowed(value, _LS_PROVIDER_VALUES)
    if key == "ls_integration":
        return _clean_allowed(value, _LS_INTEGRATION_VALUES)
    if key == "langgraph_node":
        return _clean_allowed(value, _LANGGRAPH_NODE_VALUES)
    if key == "langgraph_step":
        return _clean_langgraph_step(value)
    if key in {"status", "triage_status", "complaint_triage_status"}:
        return _clean_status(value)
    if key == "task_id":
        return _clean_task_id(value)
    if key == "task_ids":
        return _clean_task_ids(value)
    if key == "handoffs":
        return _clean_handoffs(value)
    return _DROP


def _collect_llm_usage(payload: dict[str, Any], output: dict[str, Any]) -> None:
    """只从 LangChain 明确的 LLM 输出路径提取 token 用量。

    允许的路径是 ``generations[*][*].message.kwargs.usage_metadata`` 与
    ``llm_output.token_usage``；不会遍历其他业务对象去找 usage 字段。
    """

    generations = payload.get("generations")
    if isinstance(generations, list):
        for group in generations[:MAX_ITEMS]:
            if not isinstance(group, list):
                continue
            for generation in group[:MAX_ITEMS]:
                if not isinstance(generation, dict):
                    continue
                message = generation.get("message")
                if not isinstance(message, dict):
                    continue
                kwargs = message.get("kwargs")
                if not isinstance(kwargs, dict) or "usage_metadata" not in kwargs:
                    continue
                cleaned = _numeric_tree(kwargs["usage_metadata"])
                if cleaned is not _DROP:
                    output["usage_metadata"] = cleaned
                    break

    llm_output = payload.get("llm_output")
    if isinstance(llm_output, dict) and "token_usage" in llm_output:
        cleaned = _numeric_tree(llm_output["token_usage"])
        if cleaned is not _DROP:
            output["token_usage"] = cleaned


def sanitize_trace_payload(payload: Any) -> Any:
    """LangSmith ``anonymizer`` 入口：发送前把 Run 载荷裁剪为显式安全结构。

    入参可能是 inputs、outputs、metadata，或 ``{"error": "..."}``；
    出参保持 dict，避免 SDK 在发送阶段再遇到不可序列化对象。
    """

    if not isinstance(payload, dict):
        return {}
    if set(payload.keys()) == {"error"}:
        return {"error": REDACTED_ERROR}

    output: dict[str, Any] = {}
    for key, value in list(payload.items())[:MAX_ITEMS]:
        if not isinstance(key, str) or key not in SAFE_KEYS:
            continue
        cleaned = _clean_value(key, value)
        if cleaned is not _DROP:
            output[key] = cleaned
    _collect_llm_usage(payload, output)
    return output


# 官方 anonymizer 覆盖 inputs / outputs / metadata / error，但不覆盖下列字段：
# - extra.invocation_params：LangChain 会写入模型调用参数（langsmith 0.16.10 的
#   on_chat_model_start → RunTree.extra），SDK 不会对其做匿名化；
# - extra.options / batch_size / tool_call_id 等：无法证明不含动态客户信息；
# - serialized：自定义 Runnable 可能把业务对象序列化进去；
# - attachments：可能携带文件内容；
# - events：事件载荷不经 anonymizer；
# - authorization / cookie：请求级凭证，不应出现在 Trace 载荷里。
_SENSITIVE_RUN_KWARGS = frozenset(
    {
        "serialized",
        "attachments",
        "events",
        "authorization",
        "cookie",
        "invocation_params",
    }
)


def _sanitize_run_extra(extra: Any) -> dict[str, Any]:
    """extra 只保留 metadata；应用传入的 runtime 一律丢弃。

    metadata 本身交给 SDK 的 anonymizer 处理，避免在这里二次 HMAC 化 task_id；
    runtime 只能由 SDK 后续自行注入，再经 _clean_runtime 校验。
    """

    if not isinstance(extra, dict):
        return {}
    metadata = extra.get("metadata")
    return {"metadata": metadata} if isinstance(metadata, dict) else {}


# ---------------------------------------------------------------------------
# Run 顶层字段边界：anonymizer 不覆盖这些字段，单独在 Client 入口校验。
# ---------------------------------------------------------------------------

_REDACTED_RUN_NAME = "redacted_run"
_DEFAULT_RUN_TYPE = "chain"

# 来自应用、LangChain / LangGraph 与测试的固定 Run 名称；集合外统一替换。
_RUN_NAME_VALUES = frozenset(
    {
        "ticket_agent",
        "ticket_agent_run",
        "worker_run",
        "complaint_triage_supervisor",
        "complaint_triage_aggregation",
        "policy_subagent",
        "logistics_subagent",
        "search_after_sales_knowledge",
        "get_order_logistics",
        "create_refund_tool",
        "create_exchange_tool",
        "create_complaint_tool",
        "escalate_complaint_tool",
        "create_ticket_tool",
        "update_ticket_tool",
        "change_ticket_status_tool",
        "LangGraph",
        "agent",
        "tools",
        "model",
        "complete",
        "error",
        "route_after_agent",
        "task",
        "RunnableSequence",
        "RunnableLambda",
        "ChatPromptTemplate",
        "ScriptedModel",
        "ChatDeepSeek",
        "FakeChatModel",
        "PatchToolCallsMiddleware.before_agent",
        "PatchToolCallsMiddleware.after_agent",
        "PatchToolCallsMiddleware.awrap_model_call",
        "PatchToolCallsMiddleware.awrap_tool_call",
        "FilesystemMiddleware.awrap_model_call",
        "FilesystemMiddleware.awrap_tool_call",
        "ModelRefusalMiddleware.awrap_model_call",
        "SubAgentMiddleware.awrap_model_call",
        "SummarizationMiddleware.awrap_model_call",
        "UnsupportedContentMiddleware.awrap_model_call",
        "_ParentNotifierMiddleware.after_agent",
        "_ParentNotifierMiddleware.awrap_model_call",
        "AnthropicPromptCachingMiddleware.awrap_model_call",
        "privacy_probe",
        "leaky",
        _REDACTED_RUN_NAME,
    }
)
_RUN_TYPE_VALUES = frozenset(
    {"chain", "llm", "tool", "prompt", "retriever", "embedding", "evaluator"}
)
# LangGraph 自动生成的 step tag 是有限集合，不做任意字符串匹配。
_TAG_VALUES = frozenset(
    f"{prefix}{step}" for prefix in ("graph:step:", "seq:step:") for step in range(1000)
)
_DOTTED_SEGMENT_RE = re.compile(r"^(\d{8}T\d{6}\d{6}Z)([0-9a-fA-F-]{36})$")

# SDK 注入的 runtime 字段：固定语义字段用允许值，版本 / 平台字段用结构校验。
_SDK_RUNTIME_EXACT_VALUES = {
    "sdk": frozenset({"langsmith-py"}),
    "runtime": frozenset({"python"}),
    "py_implementation": frozenset({"CPython"}),
    "library": frozenset({"langchain-core", "langsmith", "langgraph"}),
}
_SDK_RUNTIME_VERSION_KEYS = frozenset(
    {
        "sdk_version",
        "runtime_version",
        "langchain_version",
        "langchain_core_version",
        "library_version",
        "langgraph_version",
    }
)
# platform 字符串无法用允许值证明安全，直接不上传。
_SDK_RUNTIME_KEYS = frozenset(_SDK_RUNTIME_EXACT_VALUES) | _SDK_RUNTIME_VERSION_KEYS
_SDK_RUNTIME_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z.+-]{0,31}$")


def _clean_run_name(value: Any) -> str:
    if isinstance(value, str) and value in _RUN_NAME_VALUES:
        return value
    return _REDACTED_RUN_NAME


def _clean_run_type(value: Any) -> str:
    if isinstance(value, str) and value in _RUN_TYPE_VALUES:
        return value
    return _DEFAULT_RUN_TYPE


def _clean_tags(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        tag for tag in value[:MAX_ITEMS] if isinstance(tag, str) and tag in _TAG_VALUES
    ]


def _normalize_uuid(value: Any) -> uuid.UUID | None:
    """把 SDK 传入的 str / UUID 统一成 UUID；其他类型视为不可验证。"""

    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None


def _clean_dotted_order(
    value: Any,
    *,
    run_id: Any,
    parent_run_id: Any,
) -> str | None:
    """dotted_order 必须能和本次 Run 的真实身份对上，否则丢弃。

    格式校验只能证明「长得像 SDK 生成的字符串」，证明不了来源：任何人
    都能拼出「时间戳 + 合法 UUID」。因此额外要求：

    - 末段 UUID 必须等于本次 Run 的 id（SDK 用 id 拼末段）；
    - 有父 Run 时，倒数第二段 UUID 必须等于 parent_run_id；
    - 没有父 Run 时只能是单段（真正的根 Run）。

    任何一条对不上，说明这个字段不是 SDK 依据当前 Run 生成的，直接丢弃：
    宁可退回单条上传，也不上传来源不明的顺序标识。
    """

    if not isinstance(value, str):
        return None
    # 拿不到本次 Run 的真实 id 就无法证明来源，只能丢弃。
    own_id = _normalize_uuid(run_id)
    if own_id is None:
        return None

    segments = value.split(".")
    if not 1 <= len(segments) <= MAX_ITEMS:
        return None

    segment_ids: list[uuid.UUID] = []
    for segment in segments:
        match = _DOTTED_SEGMENT_RE.fullmatch(segment)
        if match is None:
            return None
        try:
            datetime.datetime.strptime(match.group(1), "%Y%m%dT%H%M%S%fZ")
            segment_ids.append(uuid.UUID(match.group(2)))
        except ValueError:
            return None

    # 末段是本 Run，前面各段是祖先链。
    if segment_ids[-1] != own_id:
        return None

    if parent_run_id is None:
        return value if len(segments) == 1 else None

    parent_id = _normalize_uuid(parent_run_id)
    if parent_id is None or len(segments) < 2:
        return None
    if segment_ids[-2] != parent_id:
        return None
    return value


def _clean_runtime(value: Any) -> dict[str, str]:
    """只保留 SDK 注入字段；应用传入的 runtime 已在 _sanitize_run_extra 丢弃。"""

    if not isinstance(value, dict):
        return {}
    cleaned: dict[str, str] = {}
    for key, item in value.items():
        if key not in _SDK_RUNTIME_KEYS or not isinstance(item, str):
            continue
        if key in _SDK_RUNTIME_EXACT_VALUES:
            if item not in _SDK_RUNTIME_EXACT_VALUES[key]:
                continue
        elif not _SDK_RUNTIME_VERSION_RE.fullmatch(item):
            continue
        cleaned[key] = item
    return cleaned


class PrivacyClient(ls.Client):
    """在官方 anonymizer 之上，丢弃 SDK 不会脱敏的载荷字段。

    只裁剪字段，不改变 Run 结构、名称、时间戳与父子关系；所有 ingest 仍然
    走 LangSmith 官方 Client 实现。
    """

    def _insert_runtime_env(self, runs: Any) -> None:
        """SDK 注入 runtime 后再按白名单校验，覆盖 create / update 两条路径。"""

        super()._insert_runtime_env(runs)
        for run in runs:
            if not isinstance(run, dict):
                continue
            extra = run.get("extra")
            if isinstance(extra, dict) and "runtime" in extra:
                extra["runtime"] = _clean_runtime(extra["runtime"])

    def create_run(self, *args: Any, **kwargs: Any) -> None:
        # SDK 允许 name / inputs / run_type 位置参数；统一转成关键字后校验。
        for key, value in zip(("name", "inputs", "run_type"), args):
            kwargs[key] = value
        args = ()
        kwargs["name"] = _clean_run_name(kwargs.get("name"))
        kwargs["run_type"] = _clean_run_type(kwargs.get("run_type"))
        kwargs["tags"] = _clean_tags(kwargs.get("tags"))
        if "dotted_order" in kwargs:
            dotted_order = _clean_dotted_order(
                kwargs["dotted_order"],
                run_id=kwargs.get("id"),
                parent_run_id=kwargs.get("parent_run_id"),
            )
            if dotted_order is None:
                kwargs.pop("dotted_order")
            else:
                kwargs["dotted_order"] = dotted_order
        for key in _SENSITIVE_RUN_KWARGS:
            kwargs.pop(key, None)
        kwargs["extra"] = _sanitize_run_extra(kwargs.get("extra"))
        return super().create_run(*args, **kwargs)

    def update_run(self, *args: Any, **kwargs: Any) -> None:
        # 更新接口的 Run ID 是位置参数，也兼容关键字传参。
        run_id = args[0] if args else kwargs.get("run_id")
        # None 表示「不更新该字段」，不能替换成占位值。
        if kwargs.get("name") is not None:
            kwargs["name"] = _clean_run_name(kwargs["name"])
        if kwargs.get("run_type") is not None:
            kwargs["run_type"] = _clean_run_type(kwargs["run_type"])
        if kwargs.get("tags") is not None:
            kwargs["tags"] = _clean_tags(kwargs["tags"])
        if "dotted_order" in kwargs:
            dotted_order = _clean_dotted_order(
                kwargs["dotted_order"],
                run_id=run_id,
                parent_run_id=kwargs.get("parent_run_id"),
            )
            if dotted_order is None:
                kwargs.pop("dotted_order")
            else:
                kwargs["dotted_order"] = dotted_order
        for key in _SENSITIVE_RUN_KWARGS:
            kwargs.pop(key, None)
        kwargs["extra"] = _sanitize_run_extra(kwargs.get("extra"))
        return super().update_run(*args, **kwargs)
