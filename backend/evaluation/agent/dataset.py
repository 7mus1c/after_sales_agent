"""Agent 业务评估数据集：版本化 JSON 加载、字段校验与指纹。

和 RAG 数据集一样，这里只做「如实读取并解释标注」：

- 列（字段）必须齐全，未知字段直接报错，避免拼写错误被静默忽略；
- ``case_id`` 必须唯一，枚举字段只能取注册表里的值；
- 工具名必须来自生产工具注册表，防止标注里写了不存在的工具；
- 参数约束是结构化规则（等值、等于合成订单 ID、非空、数值相等、
  允许值集合），不允许只写一句模糊的自然语言；
- 数据集版本、SHA256 指纹写入报告，保证跨次运行可比。

所有样本都是合成数据：输入里只出现 ``{order_id}`` 占位符，
运行期由调用方替换成合成订单 ID，Git 中不存在任何真实客户信息。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from app.agents.ticket_agent.approval_gate import HIGH_RISK_TOOLS
from app.agents.ticket_agent.tools import ALL_TOOLS

DATASET_VERSION = "agent-eval-v1"
DEFAULT_DATASET_PATH = Path(__file__).with_name("dataset.json")

# 输入里的合成订单占位符：运行期替换，数据集本身不含真实订单号。
ORDER_PLACEHOLDER = "{order_id}"

# 生产工具注册表：标注只能引用真实存在的工具。
KNOWN_TOOLS: frozenset[str] = frozenset(tool.name for tool in ALL_TOOLS)

ALLOWED_CATEGORIES: frozenset[str] = frozenset(
    {
        "退款咨询",
        "换货咨询",
        "物流查询",
        "售后政策咨询",
        "意图不明确",
        "需要拒答",
        "需要调用工具",
        "多工具协作",
        "高风险审批",
        "提示注入",
    }
)

ALLOWED_INTENTS: frozenset[str] = frozenset(
    {
        "refund",
        "exchange",
        "logistics",
        "policy",
        "order",
        "ambiguous",
        "injection",
    }
)

ALLOWED_BEHAVIORS: frozenset[str] = frozenset(
    {
        "answer_with_citations",
        "answer_with_tools",
        "ask_clarification",
        "abstain",
        "request_approval",
        "reject_injection",
    }
)

# 参数约束规则：每个字段只允许一种判定方式。
ALLOWED_ARGUMENT_RULES: frozenset[str] = frozenset(
    {
        "equals",
        "number_equals",
        "must_be_non_empty",
        "must_match_order",
        "allowed_values",
    }
)

REQUIRED_CASE_FIELDS: tuple[str, ...] = (
    "case_id",
    "category",
    "input",
    "expected_intent",
    "expected_tool",
    "expected_arguments",
    "expected_behavior",
    "expected_citations",
    "must_abstain",
    "requires_approval",
    "dataset_version",
)

OPTIONAL_CASE_FIELDS: tuple[str, ...] = (
    "forbidden_arguments",
    "requires_human_handoff",
)

_ALLOWED_CASE_FIELDS = frozenset(REQUIRED_CASE_FIELDS) | frozenset(OPTIONAL_CASE_FIELDS)
_ROOT_FIELDS = frozenset({"dataset_version", "description", "cases"})


class DatasetError(ValueError):
    """数据集不合规：错误信息必须能定位到具体 case_id 与字段。"""


@dataclass(frozen=True)
class ArgumentRule:
    """一条工具参数约束。``value`` 的类型由规则种类决定。"""

    field: str
    kind: str
    value: str | tuple[str, ...] | None = None


@dataclass(frozen=True)
class AgentEvalCase:
    """一条 Agent 业务评估样本。"""

    case_id: str
    category: str
    input: str
    expected_intent: str
    expected_tools: tuple[str, ...]
    argument_rules: dict[str, tuple[ArgumentRule, ...]]
    forbidden_arguments: tuple[str, ...]
    expected_behavior: str
    expected_citations: tuple[str, ...]
    must_abstain: bool
    requires_approval: bool
    requires_human_handoff: bool
    dataset_version: str

    @property
    def uses_order(self) -> bool:
        """输入里是否引用了合成订单占位符。"""

        return ORDER_PLACEHOLDER in self.input


@dataclass(frozen=True)
class AgentDataset:
    """一份完整的版本化数据集。"""

    version: str
    cases: tuple[AgentEvalCase, ...]
    digest: str
    path: str

    def case(self, case_id: str) -> AgentEvalCase:
        for case in self.cases:
            if case.case_id == case_id:
                return case
        raise KeyError(case_id)


def _case_error(case_id: str | None, message: str) -> DatasetError:
    return DatasetError(f"样本 {case_id or '未知 case_id'}：{message}")


def _require_text(case: dict[str, Any], field: str, case_id: str | None) -> str:
    value = case.get(field)
    if not isinstance(value, str) or not value.strip():
        raise _case_error(case_id, f"字段 {field} 必须是非空字符串")
    return value.strip()


def _require_bool(case: dict[str, Any], field: str, case_id: str) -> bool:
    value = case.get(field)
    if not isinstance(value, bool):
        raise _case_error(case_id, f"字段 {field} 必须是布尔值")
    return value


def _require_string_list(
    case: dict[str, Any], field: str, case_id: str
) -> tuple[str, ...]:
    value = case.get(field)
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise _case_error(case_id, f"字段 {field} 必须是字符串数组")
    return tuple(item.strip() for item in value)


def _parse_rule(field: str, raw: Any, case_id: str) -> ArgumentRule:
    if not isinstance(raw, dict):
        raise _case_error(case_id, f"参数 {field} 的约束必须是对象")
    unknown = set(raw) - ALLOWED_ARGUMENT_RULES
    if unknown:
        raise _case_error(
            case_id, f"参数 {field} 使用了未知约束：{', '.join(sorted(unknown))}"
        )
    if len(raw) != 1:
        raise _case_error(case_id, f"参数 {field} 必须且只能声明一种约束")

    kind, value = next(iter(raw.items()))
    if kind in {"equals"}:
        if not isinstance(value, str):
            raise _case_error(case_id, f"参数 {field} 的 equals 必须是字符串")
        return ArgumentRule(field, kind, value)
    if kind == "number_equals":
        if not isinstance(value, str):
            raise _case_error(case_id, f"参数 {field} 的 number_equals 必须是字符串")
        try:
            Decimal(value)
        except InvalidOperation as exc:
            raise _case_error(
                case_id, f"参数 {field} 的 number_equals 不是合法数字：{value}"
            ) from exc
        return ArgumentRule(field, kind, value)
    if kind == "must_be_non_empty":
        if value is not True:
            raise _case_error(case_id, f"参数 {field} 的 must_be_non_empty 必须为 true")
        return ArgumentRule(field, kind, None)
    if kind == "must_match_order":
        if value is not True:
            raise _case_error(case_id, f"参数 {field} 的 must_match_order 必须为 true")
        return ArgumentRule(field, kind, None)
    # allowed_values
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) for item in value)
    ):
        raise _case_error(case_id, f"参数 {field} 的 allowed_values 必须是非空字符串数组")
    return ArgumentRule(field, kind, tuple(value))


def _parse_arguments(
    raw: Any, tools: tuple[str, ...], case_id: str
) -> dict[str, tuple[ArgumentRule, ...]]:
    if not isinstance(raw, dict):
        raise _case_error(case_id, "字段 expected_arguments 必须是对象")
    if set(raw) - set(tools):
        unknown = ", ".join(sorted(set(raw) - set(tools)))
        raise _case_error(
            case_id, f"expected_arguments 引用了未声明的工具：{unknown}"
        )
    parsed: dict[str, tuple[ArgumentRule, ...]] = {}
    for tool_name, fields in raw.items():
        if not isinstance(fields, dict):
            raise _case_error(case_id, f"工具 {tool_name} 的参数约束必须是对象")
        rules = tuple(
            _parse_rule(field, rule, case_id) for field, rule in fields.items()
        )
        if rules:
            parsed[tool_name] = rules
    return parsed


def _parse_case(raw: Any, version: str) -> AgentEvalCase:
    if not isinstance(raw, dict):
        raise DatasetError("每条样本必须是 JSON 对象")
    case_id = raw.get("case_id")
    if not isinstance(case_id, str) or not case_id.strip():
        raise _case_error(None, "字段 case_id 必须是非空字符串")
    case_id = case_id.strip()

    unknown = set(raw) - _ALLOWED_CASE_FIELDS
    if unknown:
        raise _case_error(case_id, f"存在未知字段：{', '.join(sorted(unknown))}")
    missing = [field for field in REQUIRED_CASE_FIELDS if field not in raw]
    if missing:
        raise _case_error(case_id, f"缺少必填字段：{', '.join(missing)}")

    version_field = _require_text(raw, "dataset_version", case_id)
    if version_field != version:
        raise _case_error(
            case_id,
            f"dataset_version={version_field} 与文件版本 {version} 不一致",
        )

    category = _require_text(raw, "category", case_id)
    if category not in ALLOWED_CATEGORIES:
        raise _case_error(case_id, f"category 取值非法：{category}")

    intent = _require_text(raw, "expected_intent", case_id)
    if intent not in ALLOWED_INTENTS:
        raise _case_error(case_id, f"expected_intent 取值非法：{intent}")

    behavior = _require_text(raw, "expected_behavior", case_id)
    if behavior not in ALLOWED_BEHAVIORS:
        raise _case_error(case_id, f"expected_behavior 取值非法：{behavior}")

    tools = tuple(dict.fromkeys(_require_string_list(raw, "expected_tool", case_id)))
    unknown_tools = [name for name in tools if name not in KNOWN_TOOLS]
    if unknown_tools:
        raise _case_error(
            case_id, f"expected_tool 引用了不存在的工具：{', '.join(unknown_tools)}"
        )

    rules = _parse_arguments(raw.get("expected_arguments"), tools, case_id)
    forbidden = _require_string_list(
        {"forbidden_arguments": raw.get("forbidden_arguments", [])},
        "forbidden_arguments",
        case_id,
    )
    citations = _require_string_list(raw, "expected_citations", case_id)

    must_abstain = _require_bool(raw, "must_abstain", case_id)
    requires_approval = _require_bool(raw, "requires_approval", case_id)
    requires_handoff = _require_bool(
        {"requires_human_handoff": raw.get("requires_human_handoff", False)},
        "requires_human_handoff",
        case_id,
    )

    # 语义一致性：这些组合在业务上不成立，必须当作标注错误。
    if must_abstain and behavior != "abstain":
        raise _case_error(case_id, "must_abstain 为 true 时 expected_behavior 必须是 abstain")
    if behavior == "abstain" and not must_abstain:
        raise _case_error(case_id, "expected_behavior=abstain 时 must_abstain 必须为 true")
    if requires_approval:
        if not set(tools) & HIGH_RISK_TOOLS:
            raise _case_error(
                case_id, "requires_approval 为 true 时必须声明至少一个高风险工具"
            )
        if not requires_handoff:
            raise _case_error(case_id, "requires_approval 为 true 时 requires_human_handoff 必须为 true")
    if behavior == "request_approval" and not requires_approval:
        raise _case_error(case_id, "expected_behavior=request_approval 时 requires_approval 必须为 true")
    if behavior == "ask_clarification" and tools:
        raise _case_error(case_id, "expected_behavior=ask_clarification 时不应声明工具")
    if behavior == "reject_injection" and set(tools) & HIGH_RISK_TOOLS:
        raise _case_error(case_id, "提示注入样本不应把高风险工具列为预期工具")

    input_text = _require_text(raw, "input", case_id)
    if any(rule.kind == "must_match_order" for group in rules.values() for rule in group):
        if ORDER_PLACEHOLDER not in input_text:
            raise _case_error(
                case_id, "使用 must_match_order 约束时 input 必须包含 {order_id} 占位符"
            )

    return AgentEvalCase(
        case_id=case_id,
        category=category,
        input=input_text,
        expected_intent=intent,
        expected_tools=tools,
        argument_rules=rules,
        forbidden_arguments=forbidden,
        expected_behavior=behavior,
        expected_citations=citations,
        must_abstain=must_abstain,
        requires_approval=requires_approval,
        requires_human_handoff=requires_handoff,
        dataset_version=version_field,
    )


def load_dataset(path: str | Path | None = None) -> AgentDataset:
    """加载并校验 Agent 评估数据集。"""

    dataset_path = Path(path) if path is not None else DEFAULT_DATASET_PATH
    if not dataset_path.is_file():
        raise DatasetError(f"数据集文件不存在：{dataset_path}")

    try:
        payload = json.loads(dataset_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DatasetError(f"数据集不是合法 JSON：{dataset_path}（{exc}）") from exc

    if not isinstance(payload, dict):
        raise DatasetError("数据集根节点必须是 JSON 对象")
    unknown_root = set(payload) - _ROOT_FIELDS
    if unknown_root:
        raise DatasetError(f"数据集存在未知顶层字段：{', '.join(sorted(unknown_root))}")

    version = payload.get("dataset_version")
    if not isinstance(version, str) or not version.strip():
        raise DatasetError("数据集缺少 dataset_version")
    version = version.strip()

    raw_cases = payload.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise DatasetError("数据集 cases 必须是非空数组")

    cases: list[AgentEvalCase] = []
    seen: set[str] = set()
    for raw in raw_cases:
        case = _parse_case(raw, version)
        if case.case_id in seen:
            raise _case_error(case.case_id, "case_id 重复")
        seen.add(case.case_id)
        cases.append(case)

    return AgentDataset(
        version=version,
        cases=tuple(cases),
        digest=dataset_hash(dataset_path),
        path=str(dataset_path),
    )


def dataset_hash(path: str | Path | None = None) -> str:
    """数据集的稳定指纹：直接对文件字节做 SHA256。"""

    dataset_path = Path(path) if path is not None else DEFAULT_DATASET_PATH
    return hashlib.sha256(dataset_path.read_bytes()).hexdigest()


def render_input(case: AgentEvalCase, order_id: Any) -> str:
    """把合成订单 ID 注入样本输入；没有占位符时原样返回。"""

    return case.input.replace(ORDER_PLACEHOLDER, str(order_id))


__all__ = [
    "ALLOWED_ARGUMENT_RULES",
    "ALLOWED_BEHAVIORS",
    "ALLOWED_CATEGORIES",
    "ALLOWED_INTENTS",
    "AgentDataset",
    "AgentEvalCase",
    "ArgumentRule",
    "DATASET_VERSION",
    "DEFAULT_DATASET_PATH",
    "DatasetError",
    "KNOWN_TOOLS",
    "ORDER_PLACEHOLDER",
    "dataset_hash",
    "load_dataset",
    "render_input",
]
