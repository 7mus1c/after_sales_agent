from langchain_deepseek import ChatDeepSeek

from app.core.config import settings


def create_ticket_agent_model() -> ChatDeepSeek:
    """创建售后工单 Agent 使用的 DeepSeek 模型。"""

    return ChatDeepSeek(
        model=settings.DEEPSEEK_MODEL,
        api_key=settings.DEEPSEEK_API_KEY,
        temperature=0,
        max_retries=2,
    )
