from app.agents.ticket_agent.graph import (
    build_ticket_agent_graph,
)
from app.models.ticket import Ticket
from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import select

from tests.agents.ticket_agent.conftest import FakeChatModel


def create_initial_state(message: str):
    """
    创建集成测试使用的初始 State。
    """
    return {
        "messages": [HumanMessage(content=message)],
        "intent": None,
        "ticket_id": None,
        "task_status": "pending",
        "error": None,
    }


async def test_agent_creates_ticket_through_tool(
    ticket_agent_context,
):
    """
    完整验证 Agent 创建工单：

    1. 模型请求调用 create_ticket_tool
    2. LangGraph 路由到 ToolNode
    3. ToolNode 执行真实工具
    4. 工具调用 Ticket Service
    5. 工单写入测试数据库
    6. 模型生成最终回复
    7. Graph 正常结束
    """
    fake_model = FakeChatModel(
        responses=[
            # 第一次模型调用：请求创建工单
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_ticket_tool",
                        "args": {
                            "title": "Agent 自动化测试工单",
                            "description": ("通过 LangGraph ToolNode 创建的测试工单"),
                            "priority": "high",
                        },
                        "id": "call_create_001",
                        "type": "tool_call",
                    }
                ],
            ),
            # 第二次模型调用：工具执行完成后生成回复
            AIMessage(
                content="工单已成功创建。",
            ),
        ]
    )

    graph = build_ticket_agent_graph(fake_model)

    result = await graph.ainvoke(
        create_initial_state("帮我创建一个高优先级的售后工单"),
        context=ticket_agent_context,
        config={"recursion_limit": 20},
    )

    # Agent 最终正常结束
    assert result["task_status"] == "completed"

    # 模型至少调用两次：
    # 第一次决定调用工具，第二次组织最终回复
    assert fake_model.invocation_count == 2

    # 最终回复应来自第二次模型调用
    assert result["messages"][-1].content == ("工单已成功创建。")

    # 查询测试数据库，确认工单真实存在
    db = ticket_agent_context.db

    statement = select(Ticket).where(
        Ticket.tenant_id == ticket_agent_context.tenant_id,
        Ticket.title == "Agent 自动化测试工单",
    )

    query_result = await db.execute(statement)

    ticket = query_result.scalar_one_or_none()

    assert ticket is not None
    assert ticket.title == "Agent 自动化测试工单"
    assert ticket.priority == "high"
    assert ticket.status == "open"

    # 工单归属于当前测试用户
    assert ticket.customer_id == ticket_agent_context.user_id


async def test_customer_cannot_change_ticket_status_through_agent(
    ticket_agent_context,
):
    """
    验证客户通过 Agent 调用状态变更工具时，
    业务权限仍然有效。

    测试流程：
    1. 客户通过 Agent 创建自己的工单
    2. 模型请求调用 change_ticket_status_tool
    3. 工具执行真实权限检查
    4. 权限拒绝
    5. 数据库中的状态保持 open
    """
    fake_model = FakeChatModel(
        responses=[
            # 第一次：创建工单
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "create_ticket_tool",
                        "args": {
                            "title": "客户权限测试工单",
                            "description": ("验证客户不能通过 Agent 修改工单状态"),
                            "priority": "medium",
                        },
                        "id": "call_create_002",
                        "type": "tool_call",
                    }
                ],
            ),
            # 第二次：尝试修改状态
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "change_ticket_status_tool",
                        "args": {
                            "ticket_id": ("80bb2ab2-7412-4476-acb3-e5c4485e94f3"),
                            "new_status": "in_progress",
                        },
                        "id": "call_status_002",
                        "type": "tool_call",
                    }
                ],
            ),
            # 第三次：根据工具结果生成最终回复
            AIMessage(
                content="当前账号没有修改工单状态的权限。",
            ),
        ]
    )

    graph = build_ticket_agent_graph(fake_model)

    # 注意：
    # 这里使用工具执行时返回的真实工单 ID。
    # 为避免依赖固定 ID，实际测试中应从创建工具结果
    # 或数据库查询中取得该 ID，再构造后续工具调用。
    #
    # 本测试的完整动态 ID 版本见下方说明。
