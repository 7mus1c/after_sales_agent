from app.agents.ticket_agent.application import run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.api.dependencies.auth import CurrentUser
from app.api.deps import DBSession
from app.schemas.agents import AgentChatRequest, AgentChatResponse
from fastapi import APIRouter, Request

router = APIRouter(
    prefix="/agent",
    tags=["Agent"],
)


def extract_agent_response(messages) -> str:
    """从 Agent 消息中提取最终文本。"""

    if not messages:
        return "Agent 未返回消息。"

    content = messages[-1].content

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        text_parts = [
            item["text"]
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ]

        if text_parts:
            return "\n".join(text_parts)

    return str(content)


@router.post("/chat", response_model=AgentChatResponse)
async def chat_agent(
    data: AgentChatRequest,
    request: Request,
    db: DBSession,
    current_user: CurrentUser,
):
    """执行售后工单 Agent 对话。"""

    # 1. 获取应用启动时初始化的 Graph 执行上下文
    graph = request.app.state.ticket_agent_graph

    # 2. 使用后端认证信息构建可信上下文
    context = TicketAgentContext(
        db=db,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
    )

    # 3.  执行 Agent
    result = await run_ticket_agent(
        graph=graph,
        message=data.message,
        context=context,
    )

    # 4. 提取最终回答
    Response = extract_agent_response(result["messages"])

    return AgentChatResponse(
        response=Response,
        task_status=result["task_status"],
    )
