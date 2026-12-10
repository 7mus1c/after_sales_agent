"""确定性的 Agent 模型（仅 E2E / 预发环境显式启用）。

用途：浏览器端到端验收需要真实 API、数据库、Worker、事件持久化与 SSE，
但不应依赖外部模型服务与配额。这里提供一个可预测的模型替身：

- 输出完全由输入消息决定，不发起任何网络请求；
- 仍然通过 `bind_tools()` 返回 LangChain Runnable，装配进真实 Graph；
- 可以触发真实工具调用（建单 / 退款 / 知识检索）与真实审批中断。

生产环境默认 `AGENT_MODEL_PROVIDER=deepseek`，不会走到本模块。
"""

import re
import uuid
from collections.abc import Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableLambda

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_AMOUNT_RE = re.compile(r"(?:金额|退款)\s*[:：]?\s*(\d+(?:\.\d{1,2})?)")

_FINAL_WITHOUT_TOOL = "已收到您的请求。如需查询具体工单，请提供工单编号。"
_FINAL_AFTER_TOOL = "已根据工具执行结果完成处理。"


def _tool_call_id(seed: str, index: int) -> str:
    """稳定的 tool_call_id：同一请求重复执行得到相同值，便于幂等与恢复。"""

    digest = uuid.uuid5(uuid.NAMESPACE_URL, f"e2e-model:{seed}:{index}").hex
    return f"call_{digest[:24]}"


def _messages(prompt_value) -> list[BaseMessage]:
    if hasattr(prompt_value, "to_messages"):
        return list(prompt_value.to_messages())
    if isinstance(prompt_value, dict):
        return list(prompt_value.get("messages", []))
    return []


def _last_human(messages: Sequence[BaseMessage]) -> str:
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return str(message.content or "")
    return ""


def _decide(messages: Sequence[BaseMessage]) -> AIMessage:
    """按确定性的规则生成模型输出。"""

    # 工具已经执行过：给出终态回答，避免无限工具循环。
    if messages and isinstance(messages[-1], ToolMessage):
        return AIMessage(content=_FINAL_AFTER_TOOL)

    request = _last_human(messages)

    if "退款" in request:
        order_match = _UUID_RE.search(request)
        amount_match = _AMOUNT_RE.search(request)
        if order_match is not None:
            amount = amount_match.group(1) if amount_match else "10"
            return AIMessage(
                content="正在为您提交退款申请，需要人工审批后执行。",
                tool_calls=[
                    {
                        "id": _tool_call_id(request, 0),
                        "name": "create_refund_tool",
                        "args": {
                            "order_id": order_match.group(0),
                            "amount": amount,
                            "reason": "E2E 验收：商品破损退款",
                        },
                    }
                ],
            )

    if "创建工单" in request:
        title = request.strip().removeprefix("创建工单").strip(" ：:，,")
        return AIMessage(
            content="正在为您创建售后工单，需要人工审批后执行。",
            tool_calls=[
                {
                    "id": _tool_call_id(request, 0),
                    "name": "create_ticket_tool",
                    "args": {
                        "title": f"E2E-{title[:40] or '售后工单'}",
                        "description": request[:1000] or "E2E 验收工单",
                        "priority": "medium",
                    },
                }
            ],
        )

    if any(keyword in request for keyword in ("政策", "知识", "退货规则", "保修")):
        return AIMessage(
            content="正在检索售后知识库。",
            tool_calls=[
                {
                    "id": _tool_call_id(request, 0),
                    "name": "search_after_sales_knowledge",
                    "args": {"query": request[:500], "top_k": 5},
                }
            ],
        )

    return AIMessage(content=_FINAL_WITHOUT_TOOL)


class DeterministicTicketAgentModel:
    """与 ChatModel 接口兼容的最小实现，仅用于端到端验收。"""

    def __init__(self) -> None:
        self.bound_tools: list = []

    def bind_tools(self, tools):
        self.bound_tools = list(tools)

        async def respond(prompt_value) -> AIMessage:
            return _decide(_messages(prompt_value))

        return RunnableLambda(func=lambda prompt_value: _decide(_messages(prompt_value)), afunc=respond)
