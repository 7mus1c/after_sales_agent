import logging

from langchain_core.runnables import Runnable

from app.agents.ticket_agent.state import TicketAgentState

logger = logging.getLogger(__name__)


def create_agent_node(agent_runnable: Runnable):
    """创建 Agent 模型节点。"""

    async def agent_node(state: TicketAgentState):
        try:
            response = await agent_runnable.ainvoke(
                {
                    "messages": state["messages"],
                }
            )

        except Exception:
            # 记录完整异常，供后端排查。
            # 不把异常堆栈、密钥等内部信息返回给用户。
            logger.exception("Ticket Agent model invocation failed")

            return {
                "task_status": "failed",
                "error": "模型服务暂时不可用，请稍后重试。",
            }

        return {
            "messages": [response],
            "task_status": "running",
            "error": None,
        }

    return agent_node
