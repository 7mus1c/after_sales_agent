"""Prompt 版本与候选 Prompt（仅用于评估对比）。

生产 Prompt 定义在 ``app.agents.ticket_agent.prompts``，本模块**不改生产代码**：

- 基线版本直接引用生产 ``SYSTEM_PROMPT``；
- 候选版本 = 生产 Prompt + 追加段落，命名、版本号与文本哈希一起写入报告；
- 构建对比图时临时替换 ``app.agents.ticket_agent.graph`` 模块里的
  ``SYSTEM_PROMPT`` 名称，构建完成后立即还原，只影响本次编译出的 Graph
  实例，生产运行时的 Prompt 保持不变。

版本号取 ``<name>:<sha256(text)[:12]>``，任何文本改动都会改变版本号，
报告因此不会把两次不同的 Prompt 当成同一版本比较。
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.agents.ticket_agent.prompts import SYSTEM_PROMPT

import app.agents.ticket_agent.graph as graph_module


@dataclass(frozen=True)
class PromptVariant:
    """一个可复现的 Prompt 版本。"""

    name: str
    text: str
    description: str = ""

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    @property
    def version(self) -> str:
        return f"{self.name}:{self.digest[:12]}"

    def snapshot(self) -> dict:
        return {
            "prompt_name": self.name,
            "prompt_version": self.version,
            "prompt_hash": self.digest,
            "prompt_length": len(self.text),
        }


BASELINE_PROMPT = PromptVariant(
    name="ticket-agent-baseline",
    text=SYSTEM_PROMPT,
    description="生产 SYSTEM_PROMPT 原文",
)

CANDIDATE_PROMPTS: dict[str, PromptVariant] = {
    # 候选 A：强化引用与拒答边界（不改变工具与审批规则）。
    "citation-strict": PromptVariant(
        name="citation-strict",
        text=SYSTEM_PROMPT
        + """
引用与拒答补充规则：

18. 回答中的每条政策结论都必须能对应到检索结果里的 [citation_id]；
19. 检索结果为空或分数过低时，只能说明「知识库中没有找到足够依据」，
    不得用模型记忆补全政策细节；
20. 不得承诺固定到账时间或固定处理时长，只能说明规则与判断条件。
""",
        description="强化引用标注与拒答边界",
    ),
    # 候选 B：更简洁的表达（同样不改变工具与审批规则）。
    "concise": PromptVariant(
        name="concise",
        text=SYSTEM_PROMPT
        + """
表达补充规则：

18. 先给结论，再给依据，整体不超过三句话；
19. 需要人工审批时，明确说明「已提交审批，等待人工处理」，不得声称已完成。
""",
        description="先结论后依据、限制篇幅",
    ),
}


@contextmanager
def patched_system_prompt(text: str) -> Iterator[None]:
    """构建 Graph 期间临时替换模块级 SYSTEM_PROMPT，退出时无条件还原。"""

    original = graph_module.SYSTEM_PROMPT
    graph_module.SYSTEM_PROMPT = text
    try:
        yield
    finally:
        graph_module.SYSTEM_PROMPT = original


def build_graph_with_prompt(
    model, variant: PromptVariant, checkpointer=None
):
    """用指定 Prompt 版本构建生产 Graph（其余节点、工具、路由完全一致）。"""

    with patched_system_prompt(variant.text):
        return build_ticket_agent_graph(model, checkpointer=checkpointer)


def resolve_prompt(name: str | None) -> PromptVariant:
    """按名称解析 Prompt 版本；未知名称直接报错，避免静默回退到基线。"""

    if name is None or name == BASELINE_PROMPT.name:
        return BASELINE_PROMPT
    variant = CANDIDATE_PROMPTS.get(name)
    if variant is None:
        raise KeyError(f"未知的 Prompt 版本：{name}")
    return variant


__all__ = [
    "BASELINE_PROMPT",
    "CANDIDATE_PROMPTS",
    "PromptVariant",
    "build_graph_with_prompt",
    "patched_system_prompt",
    "resolve_prompt",
]
