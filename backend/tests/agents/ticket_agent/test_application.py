from unittest.mock import AsyncMock

from app.agents.ticket_agent.application import (
    run_ticket_agent,
)
from langchain_core.messages import HumanMessage


async def test_run_ticket_agent_initializes_state_and_invokes_graph(
    ticket_agent_context,
):
    """
    使用 Mock Graph 验证 Application 的职责。

    这里不测试 Graph 内部执行，
    因为 Graph 已由 test_graph.py 单独测试。
    """
    fake_graph = AsyncMock()

    fake_graph.ainvoke.return_value = {
        "messages": [
            HumanMessage(content="你好"),
        ],
        "intent": None,
        "ticket_id": None,
        "task_status": "completed",
        "error": None,
    }

    result = await run_ticket_agent(
        graph=fake_graph,
        message="你好",
        context=ticket_agent_context,
    )

    # Application 应调用 Graph 的 ainvoke
    fake_graph.ainvoke.assert_awaited_once()

    # 获取实际传入的参数
    call_args = fake_graph.ainvoke.await_args

    initial_state = call_args.args[0]
    kwargs = call_args.kwargs

    # 验证初始消息
    assert len(initial_state["messages"]) == 1

    assert isinstance(
        initial_state["messages"][0],
        HumanMessage,
    )

    assert initial_state["messages"][0].content == "你好"

    # 验证初始状态
    assert initial_state["intent"] is None
    assert initial_state["ticket_id"] is None
    assert initial_state["task_status"] == "pending"
    assert initial_state["error"] is None

    # 验证运行上下文
    assert kwargs["context"] is ticket_agent_context

    # 验证递归限制
    assert kwargs["config"]["recursion_limit"] == 20

    # Application 应返回 Graph 的执行结果
    assert result["task_status"] == "completed"
