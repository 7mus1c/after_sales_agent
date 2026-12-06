"""审批 RunEvent：DB CHECK、序号、SSE 不因 WAITING_APPROVAL 关闭。"""

import asyncio

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.models import AgentRun, Approval, RunEvent
from app.models.agent_run import AgentRunStatus
from app.models.approval import ApprovalStatus
from app.models.run_event import RunEventType
from app.services import run_event_service
from app.services import run_event_stream_service as stream_service

from tests.fixtures.database import TestSessionLocal


async def _run(test_user, status=AgentRunStatus.RUNNING) -> AgentRun:
    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
            message="事件测试",
            status=status,
            attempt=1,
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)
        return run


async def _approval(test_user, run_id) -> Approval:
    async with TestSessionLocal() as db:
        approval = Approval(
            tenant_id=test_user["tenant_id"],
            run_id=run_id,
            attempt=1,
            tool_call_id="tc-events",
            tool_name="create_ticket_tool",
            status=ApprovalStatus.PENDING,
            title="审批",
            payload_snapshot={"tool_name": "create_ticket_tool", "arguments": {}},
            requested_by=test_user["id"],
            expires_at=await db.scalar(select(func.now())),
        )
        db.add(approval)
        await db.commit()
        await db.refresh(approval)
        return approval


async def test_approval_events_are_valid_and_sequential(test_user):
    run = await _run(test_user)
    approval = await _approval(test_user, run.id)

    async with TestSessionLocal() as db:
        await run_event_service.record_approval_event(
            db,
            run.id,
            event_type=RunEventType.APPROVAL_REQUESTED,
            attempt=1,
            approval_id=approval.id,
        )
        await run_event_service.record_approval_event(
            db,
            run.id,
            event_type=RunEventType.APPROVAL_RESOLVED,
            attempt=1,
            approval_id=approval.id,
        )
        await db.commit()

    async with TestSessionLocal() as db:
        events = await run_event_service.list_run_events(db, run.id)
    assert [event.seq for event in events] == [1, 2]
    assert [event.event_type for event in events] == [
        RunEventType.APPROVAL_REQUESTED,
        RunEventType.APPROVAL_RESOLVED,
    ]
    assert all(event.approval_id == approval.id for event in events)


async def test_database_rejects_invalid_approval_event_structure(test_user):
    run = await _run(test_user)

    # approval_requested 缺少 approval_id：数据库 CHECK 必须拒绝。
    async with TestSessionLocal() as db:
        db.add(
            RunEvent(
                run_id=run.id,
                seq=1,
                event_type=RunEventType.APPROVAL_REQUESTED,
                attempt=1,
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()

    # step 事件携带 approval_id：同样拒绝。
    approval = await _approval(test_user, run.id)
    async with TestSessionLocal() as db:
        db.add(
            RunEvent(
                run_id=run.id,
                seq=1,
                event_type=RunEventType.STEP_STARTED,
                attempt=1,
                step_id=run.id,
                step_name="agent",
                approval_id=approval.id,
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()


async def test_waiting_approval_keeps_sse_stream_open(test_user):
    run = await _run(test_user, status=AgentRunStatus.WAITING_APPROVAL)
    approval = await _approval(test_user, run.id)

    async with TestSessionLocal() as db:
        await run_event_service.record_status_event(
            db, run.id, status=AgentRunStatus.WAITING_APPROVAL, attempt=1
        )
        await run_event_service.record_approval_event(
            db,
            run.id,
            event_type=RunEventType.APPROVAL_REQUESTED,
            attempt=1,
            approval_id=approval.id,
        )
        await db.commit()

    deadline = asyncio.get_running_loop().time() + 0.2

    async def disconnect() -> bool:
        return asyncio.get_running_loop().time() >= deadline

    frames = []
    async for frame in stream_service.stream_run_events(
        stream_service.StreamContext(
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
            run_id=run.id,
        ),
        after_seq=0,
        is_disconnected=disconnect,
        session_factory=TestSessionLocal,
        poll_interval=0.02,
        heartbeat_interval=10,
    ):
        frames.append(frame)

    # 流因测试主动断开而结束，而不是 RUN 进入终态；
    # 期间必须已经推送等待审批与审批申请事件。
    assert any("waiting_approval" in frame for frame in frames)
    assert any("approval_requested" in frame for frame in frames)
    assert not any('"status":"completed"' in frame for frame in frames)


async def test_events_continue_after_resume_and_match_history(test_user):
    """恢复后的新事件序号继续递增，历史查询与 SSE 推送结构一致。"""

    run = await _run(test_user)
    approval = await _approval(test_user, run.id)

    async with TestSessionLocal() as db:
        await run_event_service.record_status_event(
            db, run.id, status=AgentRunStatus.RUNNING, attempt=1
        )
        await run_event_service.record_approval_event(
            db,
            run.id,
            event_type=RunEventType.APPROVAL_REQUESTED,
            attempt=1,
            approval_id=approval.id,
        )
        await run_event_service.record_status_event(
            db, run.id, status=AgentRunStatus.WAITING_APPROVAL, attempt=1
        )
        # 先写事件，再把 Run 置为终态：模拟恢复后的完整事件链。
        refreshed = await db.get(AgentRun, run.id)
        refreshed.status = AgentRunStatus.COMPLETED
        await run_event_service.record_status_event(
            db, run.id, status=AgentRunStatus.COMPLETED, attempt=1
        )
        await db.commit()

    async with TestSessionLocal() as db:
        history = await run_event_service.list_run_events(db, run.id)
    assert [event.seq for event in history] == [1, 2, 3, 4]
    approval_event = history[1]
    assert approval_event.event_type == RunEventType.APPROVAL_REQUESTED
    assert approval_event.approval_id == approval.id

    async def not_disconnected() -> bool:
        return False

    frames = []
    async for frame in stream_service.stream_run_events(
        stream_service.StreamContext(
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
            run_id=run.id,
        ),
        after_seq=0,
        is_disconnected=not_disconnected,
        session_factory=TestSessionLocal,
        poll_interval=0.01,
        heartbeat_interval=10,
    ):
        frames.append(frame)

    # 终态 drain 后正常结束，帧与历史一一对应。
    assert len(frames) == len(history)
    assert [f'id: {event.seq}' for event in history] == [
        frame.splitlines()[0] for frame in frames
    ]
    assert all("approval_id" in frame for frame in frames)
