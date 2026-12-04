from typing import Annotated
from uuid import UUID

from app.agents.ticket_agent.application import extract_agent_response, run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.api.dependencies.auth import CurrentUser
from app.api.dependencies.permission import require_permission
from app.api.deps import DBSession
from app.models.agent_run import AgentRun
from app.schemas.agents import (
    AgentChatRequest,
    AgentChatResponse,
    AgentRunAccepted,
    AgentRunResponse,
    AgentRunRetryRequest,
    AgentRunSummary,
    RunEventResponse,
)
from app.services import agent_run_service, run_event_service
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status

router = APIRouter(
    prefix="/agent",
    tags=["Agent"],
)
runs_router = APIRouter(
    prefix="/runs",
    dependencies=[Depends(require_permission(agent_run_service.RUN_PERMISSION))],
)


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


@runs_router.post(
    "",
    response_model=AgentRunAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_agent_run(
    data: AgentChatRequest,
    db: DBSession,
    current_user: CurrentUser,
    idempotency_key: Annotated[
        str | None, Header(min_length=1, max_length=128, pattern=r"^[!-~]+$")
    ] = None,
):
    """保存后台任务并返回 202、Run ID 和当前状态。

    Worker 负责领取并执行。客户端可以用拿到的 ID 查询后续结果。
    """

    try:
        run = await agent_run_service.enqueue_run(
            db, current_user.tenant_id, current_user.id, data.message, idempotency_key
        )
    except agent_run_service.RunConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    return AgentRunAccepted(run_id=run.id, status=run.status)


@runs_router.get("", response_model=list[AgentRunSummary])
async def list_agent_runs(
    db: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
):
    """分页查询当前用户的 Run 摘要，按创建时间倒序返回。"""

    return await agent_run_service.list_runs(
        db, current_user.tenant_id, current_user.id, page, page_size
    )


def _require_run(run: AgentRun | None) -> AgentRun:
    """将服务层在当前用户范围内查不到记录的结果转换为 HTTP 404。"""

    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run 不存在")
    return run


@runs_router.get("/{run_id}", response_model=AgentRunResponse)
async def get_agent_run(run_id: UUID, db: DBSession, current_user: CurrentUser):
    """按 Run ID 查询本人提交的任务，包括执行状态、结果和错误。"""

    run = await agent_run_service.get_run(
        db, current_user.tenant_id, current_user.id, run_id
    )
    return _require_run(run)


@runs_router.get("/{run_id}/events", response_model=list[RunEventResponse])
async def list_agent_run_events(
    run_id: UUID,
    db: DBSession,
    current_user: CurrentUser,
    after_seq: Annotated[int, Query(ge=0)] = 0,
):
    """按序号升序返回本人 Run 的状态事件，after_seq 指定从第几条之后接着取。"""

    # 先按租户和发起人确认这条 Run 归当前用户，再读它的事件。
    run = await agent_run_service.get_run(
        db, current_user.tenant_id, current_user.id, run_id
    )
    _require_run(run)
    return await run_event_service.list_run_events(db, run_id, after_seq)


@runs_router.post("/{run_id}/cancel", response_model=AgentRunResponse)
async def cancel_agent_run(run_id: UUID, db: DBSession, current_user: CurrentUser):
    """取消排队中或执行中的 Run，返回取消后的记录。

    执行中的 Worker 会在检查到状态变化时停止这次尝试。
    """

    try:
        run = await agent_run_service.cancel_run(
            db, current_user.tenant_id, current_user.id, run_id
        )
    except agent_run_service.RunConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    return _require_run(run)


@runs_router.post(
    "/{run_id}/retry",
    response_model=AgentRunAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_agent_run(
    run_id: UUID, data: AgentRunRetryRequest, db: DBSession, current_user: CurrentUser
):
    """用详情中的失败尝试编号发起重试，沿用原 Run ID。"""

    try:
        run = await agent_run_service.retry_run(
            db, current_user.tenant_id, current_user.id, run_id, data.attempt
        )
    except agent_run_service.RunConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    run = _require_run(run)
    return AgentRunAccepted(run_id=run.id, status=run.status)


router.include_router(runs_router)
