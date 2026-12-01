from collections.abc import Sequence

import pytest_asyncio
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from langchain_core.messages import BaseMessage
from langchain_core.runnables import RunnableLambda

from tests.fixtures.database import TestSessionLocal


class FakeChatModel:
    """
    Agent 自动化测试使用的模拟模型。

    通过预设 responses 控制模型输出：
    - 普通 AIMessage：模拟模型正常回复
    - 带 tool_calls 的 AIMessage：模拟模型请求调用工具
    - Exception：模拟模型调用异常

    不会请求真实 DeepSeek API。
    """

    def __init__(
        self,
        responses: Sequence[BaseMessage | Exception],
    ):
        self.responses = list(responses)

        # 记录模型调用次数，便于验证 Agent 循环
        self.invocation_count = 0

        # 记录传入模型的工具列表
        self.bound_tools = []

    def bind_tools(self, tools):
        """
        模拟 ChatModel.bind_tools()。

        LangGraph 构建 Graph 时会调用 bind_tools，
        因此 Mock 模型必须提供这个方法。
        """
        self.bound_tools = tools

        async def fake_response(prompt_value):
            """
            模拟模型异步返回结果。

            prompt_value 是 Prompt 经过模板处理后的输入。
            测试中不需要解析它，直接返回预设结果。
            """
            self.invocation_count += 1

            if not self.responses:
                raise AssertionError("FakeChatModel 没有剩余的预设响应。")

            response = self.responses.pop(0)

            # 预设异常时，模拟模型服务调用失败
            if isinstance(response, Exception):
                raise response

            return response

        # 返回 Runnable，使其能够参与 LangChain Runnable Pipeline
        return RunnableLambda(
            # 同步调用入口，提供一个占位函数。
            func=lambda prompt_value: None,
            # 真正执行的异步 Mock 模型函数。
            afunc=fake_response,
        )


@pytest_asyncio.fixture
async def ticket_agent_context(test_user):
    """
    创建售后工单 Agent 的运行上下文。

    使用现有测试用户和测试租户：
    - db：测试数据库 Session
    - tenant_id：测试租户 ID
    - user_id：测试用户 ID

    Session 在整个测试期间保持有效。
    """
    async with TestSessionLocal() as db:
        yield TicketAgentContext(
            db=db,
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
        )
