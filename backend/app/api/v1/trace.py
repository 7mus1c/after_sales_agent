"""执行轨迹控制台 API。

全部为只读查询：
- 路由级要求 agent:trace 权限；
- Service 层按租户 + 发起人确认 Run 归属，Attempt 越界一律 404；
- Checkpoint 查询额外要求 agent:trace:checkpoint 权限，thread_id 由服务端计算；
- 快照与状态摘要均由 Service 脱敏后再返回。
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.dependencies.auth import CurrentUser
from app.api.dependencies.permission import require_permission
from app.api.deps import DBSession
from app.models.agent_run import AgentRun
from app.schemas.trace import (
    AttemptSummary,
    CheckpointDetail,
    CheckpointPage,
    KnowledgeTrace,
    ModelCallList,
    RunApprovalDetail,
    RunEventPage,
    ToolCallPage,
    TraceOverview,
)
from app.services import trace_checkpoint_service, trace_service

router = APIRouter(
    prefix="/agent/runs",
    tags=["Agent Trace"],
    dependencies=[Depends(require_permission(trace_service.TRACE_PERMISSION))],
)

checkpoint_permission = require_permission(trace_service.CHECKPOINT_PERMISSION)

PAGE_QUERY = Query(ge=1)
PAGE_SIZE_QUERY = Query(ge=1, le=100)


async def _owned_run(
    db: DBSession, current_user: CurrentUser, run_id: UUID
) -> AgentRun:
    try:
        return await trace_service.get_trace_run(
            db, current_user.tenant_id, current_user.id, run_id
        )
    except trace_service.TraceNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Run 不存在"
        ) from exc


async def _owned_attempt(
    db: DBSession, current_user: CurrentUser, run_id: UUID, attempt: int
) -> AgentRun:
    run = await _owned_run(db, current_user, run_id)
    try:
        trace_service.validate_attempt(run, attempt)
    except trace_service.TraceAttemptNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Attempt 不存在"
        ) from exc
    return run


@router.get("/{run_id}/trace", response_model=TraceOverview)
async def get_run_trace(run_id: UUID, db: DBSession, current_user: CurrentUser):
    """Run 轨迹总览：基本信息、Attempt 历史、Token 与耗时统计。"""

    run = await _owned_run(db, current_user, run_id)
    return await trace_service.get_overview(db, run)


@router.get("/{run_id}/attempts", response_model=list[AttemptSummary])
async def list_run_attempts(
    run_id: UUID, db: DBSession, current_user: CurrentUser
):
    """按 Attempt 返回执行历史，用于历史回放切换。"""

    run = await _owned_run(db, current_user, run_id)
    return await trace_service.list_attempts(db, run)


@router.get("/{run_id}/attempts/{attempt}/events", response_model=RunEventPage)
async def list_attempt_events(
    run_id: UUID,
    attempt: int,
    db: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, PAGE_QUERY] = 1,
    page_size: Annotated[int, PAGE_SIZE_QUERY] = 50,
):
    """分页返回该 Attempt 的真实 RunEvent（按 seq 升序）。"""

    run = await _owned_attempt(db, current_user, run_id, attempt)
    return await trace_service.list_attempt_events(
        db, run, attempt, page, page_size
    )


@router.get(
    "/{run_id}/attempts/{attempt}/tools", response_model=ToolCallPage
)
async def list_attempt_tools(
    run_id: UUID,
    attempt: int,
    db: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, PAGE_QUERY] = 1,
    page_size: Annotated[int, PAGE_SIZE_QUERY] = 20,
):
    """返回该 Attempt 的 Tool 调用详情（脱敏快照、状态与耗时）。"""

    run = await _owned_attempt(db, current_user, run_id, attempt)
    return await trace_service.list_tool_calls(db, run, attempt, page, page_size)


@router.get(
    "/{run_id}/attempts/{attempt}/knowledge-searches",
    response_model=KnowledgeTrace,
)
async def get_attempt_knowledge(
    run_id: UUID,
    attempt: int,
    db: DBSession,
    current_user: CurrentUser,
):
    """返回该 Attempt 的 RAG 检索记录与当前仍可访问的引用。"""

    run = await _owned_attempt(db, current_user, run_id, attempt)
    return await trace_service.get_knowledge_trace(
        db, run, current_user.id, attempt
    )


@router.get(
    "/{run_id}/attempts/{attempt}/approvals",
    response_model=list[RunApprovalDetail],
)
async def list_attempt_approvals(
    run_id: UUID,
    attempt: int,
    db: DBSession,
    current_user: CurrentUser,
):
    """返回真正属于该 Run 与 Attempt 的审批记录与决策结果。"""

    run = await _owned_attempt(db, current_user, run_id, attempt)
    return await trace_service.list_run_approvals(db, run, attempt)


@router.get(
    "/{run_id}/attempts/{attempt}/model-calls",
    response_model=ModelCallList,
)
async def list_attempt_model_calls(
    run_id: UUID,
    attempt: int,
    db: DBSession,
    current_user: CurrentUser,
):
    """返回该 Attempt 的模型调用明细与真实 Token 统计。"""

    run = await _owned_attempt(db, current_user, run_id, attempt)
    return await trace_service.list_attempt_model_calls(db, run, attempt)


@router.get(
    "/{run_id}/attempts/{attempt}/checkpoints",
    response_model=CheckpointPage,
    dependencies=[Depends(checkpoint_permission)],
)
async def list_attempt_checkpoints(
    run_id: UUID,
    attempt: int,
    db: DBSession,
    current_user: CurrentUser,
    page: Annotated[int, PAGE_QUERY] = 1,
    page_size: Annotated[int, PAGE_SIZE_QUERY] = 20,
):
    """授权只读查看该 Attempt 的 Checkpoint 元信息。"""

    run = await _owned_attempt(db, current_user, run_id, attempt)
    return await trace_checkpoint_service.list_checkpoints(
        db,
        thread_id=trace_checkpoint_service.checkpoint_thread_id(run, attempt),
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{run_id}/attempts/{attempt}/checkpoints/{checkpoint_id}",
    response_model=CheckpointDetail,
    dependencies=[Depends(checkpoint_permission)],
)
async def get_attempt_checkpoint(
    run_id: UUID,
    attempt: int,
    checkpoint_id: str,
    db: DBSession,
    current_user: CurrentUser,
):
    """授权只读查看单个 Checkpoint 的安全状态摘要。"""

    run = await _owned_attempt(db, current_user, run_id, attempt)
    if not trace_checkpoint_service.is_valid_checkpoint_id(checkpoint_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Checkpoint 不存在"
        )
    detail = await trace_checkpoint_service.get_checkpoint(
        db,
        thread_id=trace_checkpoint_service.checkpoint_thread_id(run, attempt),
        checkpoint_id=checkpoint_id,
    )
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Checkpoint 不存在"
        )
    return detail
