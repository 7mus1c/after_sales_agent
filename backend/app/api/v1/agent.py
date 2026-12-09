import re
from typing import Annotated
from uuid import UUID, uuid4

from app.agents.ticket_agent.application import extract_agent_response, run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.api.dependencies.auth import CurrentUser, bearer_scheme, get_current_user
from app.api.dependencies.permission import require_permission
from app.api.deps import DBSession
from app.models.agent_run import AgentRun
from app.observability import capture_trace_context, set_span_attributes, span
from app.schemas.agents import (
    AgentChatRequest,
    AgentChatResponse,
    AgentRunAccepted,
    AgentRunResponse,
    AgentRunRetryRequest,
    AgentRunSummary,
    RunEventResponse,
)
from app.services import agent_run_service, run_event_service, run_event_stream_service
from app.services.run_event_stream_service import StreamContext
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials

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
    # 同步聊天没有 Run 记录，用一次性线程 ID 隔离 Checkpoint，避免串状态。
    result = await run_ticket_agent(
        graph=graph,
        message=data.message,
        context=context,
        thread_id=f"chat-{uuid4()}",
    )

    # 4. 提取最终回答
    Response = extract_agent_response(result["messages"])

    # 5. 引用由后端在检索时写入可信 Context，前端只展示真实 Chunk。
    return AgentChatResponse(
        response=Response,
        task_status=result["task_status"],
        citations=list(context.knowledge_citations.values()),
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

    创建 Run 的 Trace 上下文会随记录一起落库：Worker 是独立进程，
    只有持久化 W3C traceparent 才能把后续执行关联到本次 API 请求。
    trace_id 只用于观测，不参与任何身份或权限判断。
    """

    with span(
        "run.create",
        attributes={
            "tenant_id": str(current_user.tenant_id),
            "agent.component": "api",
        },
    ) as current_span:
        trace_parent, trace_state = capture_trace_context()
        try:
            run = await agent_run_service.enqueue_run(
                db,
                current_user.tenant_id,
                current_user.id,
                data.message,
                idempotency_key,
                trace_parent=trace_parent,
                trace_state=trace_state,
            )
        except agent_run_service.RunConflict as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc
        set_span_attributes(
            current_span,
            run_id=str(run.id),
            attempt=run.attempt,
            run_status=str(run.status),
        )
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


# SSE 单独建 router：runs_router 的 router 级权限依赖持有 yield Session，
# 若挂在那里，Session 会一直活到流式响应结束。
sse_router = APIRouter(prefix="/runs")


async def authorize_run_stream(
    run_id: UUID,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer_scheme)],
) -> StreamContext:
    """在响应开始前完成认证、权限和 Run 归属校验，返回前关闭 Session。"""

    factory = run_event_stream_service.get_session_factory()
    async with factory() as db:
        user = await get_current_user(db=db, credentials=credentials)
        check_permission = require_permission(agent_run_service.RUN_PERMISSION)
        await check_permission(db=db, current_user=user)
        run = await agent_run_service.get_run(
            db, user.tenant_id, user.id, run_id
        )
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Run 不存在"
            )
        context = StreamContext(
            tenant_id=user.tenant_id, user_id=user.id, run_id=run.id
        )
    return context


def _resolve_start_seq(last_event_id: str | None, after_seq: int) -> int:
    """Last-Event-ID 优先；存在但非法时返回 400，不静默回退。"""

    if last_event_id is None:
        return after_seq
    if re.fullmatch(r"[0-9]+", last_event_id) is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Last-Event-ID 必须为非负整数",
        )
    return int(last_event_id)


@sse_router.get("/{run_id}/events/stream")
async def stream_agent_run_events(
    run_id: UUID,
    request: Request,
    context: Annotated[StreamContext, Depends(authorize_run_stream)],
    after_seq: Annotated[int, Query(ge=0)] = 0,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
):
    """按序号实时推送 Run 事件，支持 after_seq 与 Last-Event-ID 恢复。"""

    start_seq = _resolve_start_seq(last_event_id, after_seq)
    stream = run_event_stream_service.stream_run_events(
        context,
        after_seq=start_seq,
        is_disconnected=request.is_disconnected,
        session_factory=run_event_stream_service.get_session_factory(),
    )
    return StreamingResponse(
        stream,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


router.include_router(runs_router)
router.include_router(sse_router)
