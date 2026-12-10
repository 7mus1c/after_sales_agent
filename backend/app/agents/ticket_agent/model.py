from langchain_deepseek import ChatDeepSeek

from app.agents.ticket_agent.deterministic_model import DeterministicTicketAgentModel
from app.core.config import settings


def create_ticket_agent_model():
    """创建售后工单 Agent 使用的模型。

    默认使用真实 DeepSeek。只有显式配置 `AGENT_MODEL_PROVIDER=fake`
    时才返回确定性模型（浏览器 E2E / 预发验收），不会静默降级。
    """

    if settings.AGENT_MODEL_PROVIDER == "fake":
        return DeterministicTicketAgentModel()
    if settings.AGENT_MODEL_PROVIDER != "deepseek":
        raise ValueError(
            "AGENT_MODEL_PROVIDER 只支持 deepseek / fake，"
            f"当前为 {settings.AGENT_MODEL_PROVIDER!r}"
        )

    return ChatDeepSeek(
        model=settings.DEEPSEEK_MODEL,
        api_key=settings.DEEPSEEK_API_KEY,
        temperature=0,
        max_retries=2,
    )
