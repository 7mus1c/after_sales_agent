import pytest
from app.agents.ticket_agent.nodes.agent_node import (
    create_agent_node,
)
from app.agents.ticket_agent.nodes.complete_node import (
    complete_node,
)
from app.agents.ticket_agent.nodes.error_node import (
    error_node,
)
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda


@pytest.mark.asyncio
async def test_agent_node_returns_model_message():
    """
    Agent Node 正常调用模型后：
    - 返回模型消息
    - task_status 设置为 running
    - error 清空
    """
    expected_message = AIMessage(content="这是模型回复")

    async def fake_model_response(input_value):
        return expected_message

    runnable = RunnableLambda(
        func=lambda input_value: None,
        afunc=fake_model_response,
    )

    agent_node = create_agent_node(runnable)

    state = {
        "messages": [],
        "intent": None,
        "ticket_id": None,
        "task_status": "pending",
        "error": None,
    }

    result = await agent_node(state)

    assert result["messages"] == [expected_message]
    assert result["task_status"] == "running"
    assert result["error"] is None


@pytest.mark.asyncio
async def test_agent_node_handles_model_exception():
    """
    模型调用异常时，Agent Node 不应直接抛出异常。

    按当前实现：
    - 记录异常日志
    - task_status 设置为 failed
    - 返回安全的错误信息
    """

    async def fake_model_response(input_value):
        raise RuntimeError("模拟模型服务异常")

    runnable = RunnableLambda(
        func=lambda input_value: None,
        afunc=fake_model_response,
    )

    agent_node = create_agent_node(runnable)

    state = {
        "messages": [],
        "intent": None,
        "ticket_id": None,
        "task_status": "pending",
        "error": None,
    }

    result = await agent_node(state)

    assert result["task_status"] == "failed"
    assert result["error"] == "模型服务暂时不可用，请稍后重试。"


def test_complete_node_marks_task_completed():
    """
    Complete Node 应将任务状态设置为 completed。
    """
    result = complete_node(
        {
            "task_status": "running",
            "error": None,
        }
    )

    assert result["task_status"] == "completed"
    assert result["error"] is None


def test_error_node_marks_task_failed():
    """
    Error Node 应生成错误消息，并标记任务失败。
    """
    result = error_node(
        {
            "task_status": "failed",
            "error": "模型服务暂时不可用",
        }
    )

    assert result["task_status"] == "failed"
    assert result["error"] == "模型服务暂时不可用"

    # 错误节点向 State 写入 AIMessage
    assert len(result["messages"]) == 1

    assert "模型服务暂时不可用" in result["messages"][0].content
