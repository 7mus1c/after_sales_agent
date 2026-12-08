"""真实答案生成链路的评测适配器。

这里**不实现新的生成器**：评测直接复用同步聊天接口 ``POST /agent/chat`` 所用的
同一套生产入口：

    graph = build_ticket_agent_graph(model)      # 生产图
    state = await run_ticket_agent(graph, question, context, thread_id=...)
    answer = extract_agent_response(state["messages"])

引用同样来自生产链路：知识库工具在真实检索并复核权限后写入
``TicketAgentContext.knowledge_citations``，同步聊天接口就是把它直接返回给前端。
评测只读取这份数据，不伪造、不补全。

``is_real_model`` 用来标记本次生成是否使用了真实模型：Fake LLM 只能验证评测
逻辑，报告里必须能一眼看出生成质量结论是否来自真实模型。
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

from app.agents.ticket_agent.application import (
    extract_agent_response,
    run_ticket_agent,
)
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.agents.ticket_agent.model import create_ticket_agent_model
from app.core.config import settings
from app.db.session import AsyncSessionLocal


@dataclass(frozen=True)
class GeneratedAnswer:
    """一次生成的真实产出：答案文本 + 生产链路实际返回的引用。"""

    answer: str
    citations: tuple[dict, ...]


class GenerationFailedError(RuntimeError):
    """生产链路明确报告任务失败（模型或工具异常），不能当成答案参与判分。"""


class ProductionAnswerGenerator:
    """用生产答案生成链路回答评测问题。

    graph 由调用方注入：默认是真实 DeepSeek 模型构建的生产图；
    测试可以注入同一张图 + Fake ChatModel，走完全相同的代码路径。
    """

    def __init__(
        self,
        graph,
        *,
        model_name: str,
        is_real_model: bool,
        session_factory=AsyncSessionLocal,
        thread_prefix: str = "rag-eval",
    ) -> None:
        self.graph = graph
        self.model_name = model_name
        self.is_real_model = is_real_model
        self.session_factory = session_factory
        self.thread_prefix = thread_prefix

    async def generate(
        self, *, question: str, tenant_id: UUID, user_id: UUID
    ) -> GeneratedAnswer:
        """同步聊天模式：请求级 Session + 每次独立的 thread_id。"""

        async with self.session_factory() as db:  # type: AsyncSession
            context = TicketAgentContext(
                db=db, tenant_id=tenant_id, user_id=user_id
            )
            state = await run_ticket_agent(
                self.graph,
                question,
                context,
                thread_id=f"{self.thread_prefix}-{uuid4()}",
            )
        # 生产图把模型异常收敛成 task_status="failed"：这属于生成失败，
        # 不能拿一个空答案去算「答错」，否则失败会被伪装成指标下降。
        if state.get("task_status") == "failed":
            raise GenerationFailedError(state.get("error") or "Agent 执行失败，未返回答案")
        return GeneratedAnswer(
            answer=extract_agent_response(state["messages"]),
            # 生产链路写入的是 citation_id → 结构化引用，这里按写入顺序取出。
            citations=tuple(context.knowledge_citations.values()),
        )


def build_production_generator(
    *, session_factory=AsyncSessionLocal
) -> ProductionAnswerGenerator:
    """按仓库配置构建真实生成链路（DeepSeek + 生产 Graph）。"""

    model = create_ticket_agent_model()
    graph = build_ticket_agent_graph(model)
    return ProductionAnswerGenerator(
        graph,
        model_name=settings.DEEPSEEK_MODEL,
        is_real_model=True,
        session_factory=session_factory,
    )


__all__ = [
    "GeneratedAnswer",
    "ProductionAnswerGenerator",
    "build_production_generator",
]
