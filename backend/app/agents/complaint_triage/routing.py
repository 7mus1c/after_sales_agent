"""复杂投诉研判的确定性入口路由。

目标：只有真正复杂的投诉才启动 Deep Agents 多 Agent 研判。
普通订单查询、物流查询、政策咨询、简单投诉继续走原有单 Agent 流程。

路由只依据用户消息中的确定性信号，不调用模型：
- 投诉/维权类关键词；
- 复杂度信号（多次、反复、一直、破损、质量问题等）；
- 监管/法律升级信号（12315、消协、起诉、律师函等）。

该模块不读取权限、不访问数据库，也不执行任何业务写操作。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 投诉类信号：出现这些词说明用户在表达不满或维权诉求。
COMPLAINT_TERMS: tuple[str, ...] = (
    "投诉",
    "举报",
    "维权",
    "曝光",
    "欺诈",
    "虚假宣传",
    "霸王条款",
    "拒不",
    "拒绝处理",
    "推诿",
    "态度恶劣",
)

# 复杂度信号：单独出现不构成复杂投诉，需要与投诉信号组合。
COMPLEXITY_TERMS: tuple[str, ...] = (
    "多次",
    "反复",
    "一直",
    "迟迟",
    "长期",
    "严重",
    "损失",
    "损坏",
    "破损",
    "漏发",
    "错发",
    "少发",
    "少件",
    "空包",
    "丢件",
    "没有收到",
    "未收到",
    "虚假签收",
    "快递员",
    "联系不上",
    "质量问题",
    "无法使用",
    "没有解决",
    "未解决",
    "没人处理",
    "第几次",
    "退一赔三",
)

# 监管/法律升级信号：单项即可进入研判。
ESCALATION_TERMS: tuple[str, ...] = (
    "12315",
    "消协",
    "消费者协会",
    "市场监督",
    "工商",
    "起诉",
    "律师函",
    "法院",
)

_WHITESPACE = re.compile(r"\s+")
# 长文本额外阈值：投诉信号 + 长描述通常意味着问题复杂。
_LONG_MESSAGE_THRESHOLD = 120


@dataclass(frozen=True)
class TriageDecision:
    """确定性路由结果。"""

    should_triage: bool
    intent: str
    reasons: tuple[str, ...]

    @property
    def status(self) -> str:
        return "routed_to_triage" if self.should_triage else "single_agent"


def _hits(text: str, terms: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(term for term in terms if term in text)


def classify_complaint_request(message: str) -> TriageDecision:
    """判断消息是否进入复杂投诉研判。

    命中规则（满足任一）：
    1. 出现监管/法律升级信号；
    2. 投诉信号 + 至少一个复杂度信号；
    3. 至少两个不同的投诉信号；
    4. 投诉信号 + 长文本描述。
    """

    text = _WHITESPACE.sub(" ", (message or "")).strip().lower()
    if not text:
        return TriageDecision(False, "after_sales_support", ("empty_message",))

    complaint_hits = _hits(text, COMPLAINT_TERMS)
    complexity_hits = _hits(text, COMPLEXITY_TERMS)
    escalation_hits = _hits(text, ESCALATION_TERMS)

    reasons: list[str] = []
    if escalation_hits:
        reasons.append("escalation_signal")
    if complaint_hits and complexity_hits:
        reasons.append("complaint_with_complexity")
    if len(complaint_hits) >= 2:
        reasons.append("multiple_complaint_signals")
    if complaint_hits and len(text) >= _LONG_MESSAGE_THRESHOLD:
        reasons.append("complaint_with_long_description")

    should_triage = bool(reasons)
    if should_triage:
        intent = "complaint_triage"
    elif complaint_hits:
        intent = "complaint"
    else:
        intent = "after_sales_support"

    return TriageDecision(should_triage, intent, tuple(reasons))
