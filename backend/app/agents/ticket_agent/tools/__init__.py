"""Agent 可用的全部业务工具。

顺序保持不变：工单工具在前，新增的订单 / 售后工具追加在后，
避免影响既有工具白名单与 Prompt 的兼容性。
"""

from app.agents.ticket_agent.tools.after_sales_tools import AFTER_SALES_TOOLS
from app.agents.ticket_agent.tools.knowledge_tools import KNOWLEDGE_TOOLS
from app.agents.ticket_agent.tools.order_tools import ORDER_TOOLS
from app.agents.ticket_agent.tools.ticket_tools import TICKET_TOOLS

ALL_TOOLS = [*TICKET_TOOLS, *ORDER_TOOLS, *AFTER_SALES_TOOLS, *KNOWLEDGE_TOOLS]

__all__ = [
    "AFTER_SALES_TOOLS",
    "ALL_TOOLS",
    "KNOWLEDGE_TOOLS",
    "ORDER_TOOLS",
    "TICKET_TOOLS",
]
