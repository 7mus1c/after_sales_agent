"""验证 Run 事件的 SSE 订阅、恢复、认证和 Session 生命周期。"""

import asyncio
import json
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from app.core.security import create_access_token
from app.models import Permission, Role, RolePermission, Tenant, User, UserRole
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.run_event import RunEvent, RunEventType
from app.schemas.agents import RunEventResponse
from app.services import agent_run_service, run_event_service
from app.services import run_event_stream_service as stream_service
from app.workers import agent_runs
from sqlalchemy import delete, func, select, update

from tests.fixtures.auth import create_test_user
from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"


def _auth(token, **extra):
    return {"Authorization": f"Bearer {token}", **extra}


def _token_for(user):
    return create_access_token(str(user["id"]), str(user["tenant_id"]))


def _stream_url(run_id):
    return f"{RUNS_URL}/{run_id}/events/stream"


async def _submit(client, token, message="查询我的工单"):
    response = await client.post(
        RUNS_URL, json={"message": message}, headers=_auth(token)
    )
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


async def _claim(run_id):
    """只领取指定 Run，不碰全局 Worker 队列里的其他 queued Run。"""

    target_id = UUID(run_id)
    async with TestSessionLocal.begin() as db:
        run = await db.scalar(
            update(AgentRun)
            .where(
                AgentRun.id == target_id,
                AgentRun.status == AgentRunStatus.QUEUED,
            )
            .values(
                status=AgentRunStatus.RUNNING,
                attempt=AgentRun.attempt + 1,
                started_at=func.clock_timestamp(),
                deadline_at=func.clock_timestamp() + timedelta(seconds=30),
            )
            .returning(AgentRun)
        )
        assert run is not None, f"Run {run_id} 当前不在 queued 状态"
        # 与 claim_next_run 一致：状态和 running 事件在同一事务提交。
        await run_event_service.record_status_event(
            db, run.id, status=AgentRunStatus.RUNNING, attempt=run.attempt
        )
        return run


async def _fail(run, error="测试失败"):
    async with TestSessionLocal.begin() as db:
        assert await agent_run_service.fail_run(db, run, error)


async def _complete(run):
    async with TestSessionLocal.begin() as db:
        assert await agent_run_service.complete_run(
            db, run, result="已完成", ticket_id=None
        )


async def _set_status(run_id, status):
    async with TestSessionLocal.begin() as db:
        await db.execute(
            update(AgentRun).where(AgentRun.id == UUID(run_id)).values(status=status)
        )


async def _write_event(run_id, status, attempt=1, error=None):
    async with TestSessionLocal.begin() as db:
        return await run_event_service.record_status_event(
            db, UUID(run_id), status=status, attempt=attempt, error=error
        )


def _blocks(text):
    return [block for block in text.split("\n\n") if block.strip()]


def _parse(block):
    parsed = {}
    for line in block.split("\n"):
        if line.startswith("id: "):
            parsed["id"] = int(line[4:])
        elif line.startswith("event: "):
            parsed["event"] = line[7:]
        elif line.startswith("data: "):
            parsed["data"] = json.loads(line[6:])
        elif line.startswith(":"):
            parsed["comment"] = line
    return parsed


def _context(user, run_id):
    return stream_service.StreamContext(
        tenant_id=user["tenant_id"], user_id=user["id"], run_id=UUID(run_id)
    )


class TrackingFactory:
    """记录 Session 创建/关闭的工厂，用于验证每轮释放。"""

    def __init__(self, base):
        self.base = base
        self.opened = []
        self.closed = []
        self.active = 0
        self.on_open = None

    def __call__(self):
        session = self.base()
        token = object()
        self.opened.append(token)
        self.active += 1
        original_close = session.close

        async def tracked_close():
            self.closed.append(token)
            self.active -= 1
            await original_close()

        session.close = tracked_close
        if self.on_open is not None:
            self.on_open()
        return session


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    """把 SSE Service 和 Worker 都指向 PostgreSQL 测试库。"""

    monkeypatch.setattr(stream_service, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)


async def test_sse_basic_event_push(client, test_token):
    """A：历史事件按 seq 升序推送，帧格式与响应头正确。"""

    run_id = await _submit(client, test_token)
    run = await _claim(run_id)
    await _fail(run)

    response = await client.get(_stream_url(run_id), headers=_auth(test_token))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["connection"] == "keep-alive"

    frames = [_parse(block) for block in _blocks(response.text)]
    assert [frame["id"] for frame in frames] == [1, 2, 3]
    assert all(frame["event"] == "run_event" for frame in frames)
    assert frames[0]["data"]["run_id"] == run_id
    assert frames[0]["data"]["event_type"] == "status_changed"
    assert frames[0]["data"]["seq"] == 1
    assert frames[2]["data"]["status"] == "failed"
    assert frames[2]["data"]["error"] == "测试失败"
    assert frames[2]["data"]["created_at"]


async def test_sse_after_seq_and_last_event_id(client, test_token):
    """B/C：after_seq 补齐；Last-Event-ID 优先且严格校验。"""

    run_id = await _submit(client, test_token)
    run = await _claim(run_id)
    await _fail(run)
    url = _stream_url(run_id)

    response = await client.get(f"{url}?after_seq=1", headers=_auth(test_token))
    assert [f["id"] for f in map(_parse, _blocks(response.text))] == [2, 3]

    headers = _auth(test_token, **{"Last-Event-ID": "2"})
    response = await client.get(f"{url}?after_seq=1", headers=headers)
    assert [f["id"] for f in map(_parse, _blocks(response.text))] == [3]

    for invalid in ("-1", "abc", " ", "1.5", ""):
        response = await client.get(
            url, headers=_auth(test_token, **{"Last-Event-ID": invalid})
        )
        assert response.status_code == 400, invalid


@pytest.mark.parametrize(
    "headers_factory,expected",
    [
        (lambda token, run_id, test_agent: {}, 401),
        (lambda token, run_id, test_agent: {"Authorization": "Bearer invalid"}, 401),
    ],
    ids=["missing-token", "invalid-token"],
)
async def test_sse_authentication(
    client, test_token, test_agent, headers_factory, expected
):
    """D：缺失和无效 Token 都被拒绝。"""

    run_id = await _submit(client, test_token)
    response = await client.get(
        _stream_url(run_id), headers=headers_factory(test_token, run_id, test_agent)
    )
    assert response.status_code == expected


async def test_sse_disabled_user(client, test_token, test_user):
    """D：已停用用户返回 401。"""

    run_id = await _submit(client, test_token)
    async with TestSessionLocal.begin() as db:
        await db.execute(
            update(User).where(User.id == test_user["id"]).values(is_active=False)
        )
    response = await client.get(_stream_url(run_id), headers=_auth(test_token))
    assert response.status_code == 401


async def test_sse_permission_and_ownership(
    client, test_token, test_agent, test_tenant
):
    """D：无权限 403，其他用户和其他租户的 Run 都是 404，Last-Event-ID 不能越权。"""

    run_id = await _submit(client, test_token)

    async with TestSessionLocal.begin() as db:
        await db.execute(delete(AgentRun).where(AgentRun.id == UUID(run_id)))
    missing = await client.get(
        _stream_url(run_id),
        headers=_auth(test_token, **{"Last-Event-ID": "0"}),
    )
    assert missing.status_code == 404

    other_id = await _submit(client, _token_for(test_agent))
    assert (
        await client.get(
            _stream_url(other_id),
            headers=_auth(test_token, **{"Last-Event-ID": "0"}),
        )
    ).status_code == 404

    # 生产代码里权限校验先于 Run 查询；删掉 ticket:read 后所有请求都会先拿到
    # 403，所以这一步必须放在上面的 404 场景之后执行。
    async with TestSessionLocal.begin() as db:
        permission_id = await db.scalar(
            select(Permission.id).where(Permission.code == "ticket:read")
        )
        await db.execute(
            delete(RolePermission).where(
                RolePermission.role_id == test_tenant["customer_role_id"],
                RolePermission.permission_id == permission_id,
            )
        )
    forbidden = await client.get(_stream_url(run_id), headers=_auth(test_token))
    assert forbidden.status_code == 403

    async with TestSessionLocal.begin() as db:
        outsider_tenant = Tenant(
            code=f"other-{test_tenant['code']}", name="Other test tenant"
        )
        db.add(outsider_tenant)
        await db.flush()
        role = Role(tenant_id=outsider_tenant.id, name="Customer", code="customer")
        db.add(role)
        await db.flush()
        permission_id = await db.scalar(
            select(Permission.id).where(Permission.code == "ticket:read")
        )
        db.add(RolePermission(role_id=role.id, permission_id=permission_id))
        await db.flush()
        outsider_id, outsider_code, role_id = (
            outsider_tenant.id,
            outsider_tenant.code,
            role.id,
        )
    try:
        outsider = await create_test_user(
            outsider_id, outsider_code, role_id, "outsider", "outsider@example.com"
        )
        assert (
            await client.get(_stream_url(other_id), headers=_auth(_token_for(outsider)))
        ).status_code == 404
    finally:
        async with TestSessionLocal.begin() as db:
            await db.execute(delete(UserRole).where(UserRole.tenant_id == outsider_id))
            await db.execute(delete(User).where(User.tenant_id == outsider_id))
            await db.execute(
                delete(RolePermission).where(RolePermission.role_id == role_id)
            )
            await db.execute(delete(Role).where(Role.id == role_id))
            await db.execute(delete(Tenant).where(Tenant.id == outsider_id))


async def test_sse_generator_receives_events_after_start(client, test_token, test_user):
    """E：连接建立后写入的新事件能被收到，序号继续递增。"""

    run_id = await _submit(client, test_token)
    tracker = TrackingFactory(TestSessionLocal)
    polled = asyncio.Event()
    tracker.on_open = polled.set

    async def disconnected():
        return False

    stream = stream_service.stream_run_events(
        _context(test_user, run_id),
        after_seq=0,
        is_disconnected=disconnected,
        session_factory=tracker,
        poll_interval=0.01,
        heartbeat_interval=999,
    )
    first = asyncio.create_task(stream.__anext__())
    await asyncio.wait_for(polled.wait(), timeout=2)
    assert 'seq":1' in await asyncio.wait_for(first, timeout=2)

    await _claim(run_id)
    second = await asyncio.wait_for(stream.__anext__(), timeout=2)
    assert second.startswith("id: 2\n")
    assert '"status":"running"' in second
    await stream.aclose()


async def test_sse_heartbeat_keeps_cursor(client, test_token, test_user):
    """F：无事件时收到心跳，心跳不带 id，也不推进 last_seq。"""

    run_id = await _submit(client, test_token)

    async def disconnected():
        return False

    stream = stream_service.stream_run_events(
        _context(test_user, run_id),
        after_seq=1,
        is_disconnected=disconnected,
        session_factory=TrackingFactory(TestSessionLocal),
        poll_interval=0.01,
        heartbeat_interval=0.05,
    )
    heartbeat = await asyncio.wait_for(stream.__anext__(), timeout=2)
    assert heartbeat == ": heartbeat\n\n"

    await _claim(run_id)
    frame = await asyncio.wait_for(stream.__anext__(), timeout=2)
    assert frame.startswith("id: 2\n")
    await stream.aclose()


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
async def test_sse_closes_on_terminal(client, test_token, test_user, terminal):
    """G：三种终态事件发完后连接正常结束。"""

    run_id = await _submit(client, test_token)
    run = await _claim(run_id)
    if terminal == "completed":
        await _complete(run)
    elif terminal == "failed":
        await _fail(run)
    else:
        response = await client.post(
            f"{RUNS_URL}/{run_id}/cancel", headers=_auth(test_token)
        )
        assert response.status_code == 200

    async def disconnected():
        return False

    frames = [
        text
        async for text in stream_service.stream_run_events(
            _context(test_user, run_id),
            after_seq=0,
            is_disconnected=disconnected,
            session_factory=TrackingFactory(TestSessionLocal),
            poll_interval=0.01,
            heartbeat_interval=999,
        )
    ]
    parsed = [_parse(frame) for frame in frames]
    assert [frame["id"] for frame in parsed] == [1, 2, 3]
    assert parsed[-1]["data"]["status"] == terminal


async def test_sse_terminal_drains_history_in_batches(client, test_token, test_user):
    """G：Run 已终态但事件分多批时先补齐再关闭，不因批次含终态就提前结束。"""

    run_id = await _submit(client, test_token)
    await _claim(run_id)
    async with TestSessionLocal.begin() as db:
        await db.execute(
            update(AgentRun)
            .where(AgentRun.id == UUID(run_id))
            .values(status="completed")
        )
        for _ in range(5):
            await run_event_service.record_status_event(
                db, UUID(run_id), status=AgentRunStatus.RUNNING, attempt=1
            )

    async def disconnected():
        return False

    frames = [
        _parse(text)
        async for text in stream_service.stream_run_events(
            _context(test_user, run_id),
            after_seq=0,
            is_disconnected=disconnected,
            session_factory=TrackingFactory(TestSessionLocal),
            batch_size=2,
            poll_interval=0.01,
            heartbeat_interval=999,
        )
    ]
    assert [frame["id"] for frame in frames] == [1, 2, 3, 4, 5, 6, 7]


async def test_sse_terminal_with_no_pending_events_closes(
    client, test_token, test_user
):
    """G：Run 已终态且无剩余事件时立即关闭。"""

    run_id = await _submit(client, test_token)
    await _set_status(run_id, AgentRunStatus.COMPLETED)

    async def disconnected():
        return False

    frames = [
        text
        async for text in stream_service.stream_run_events(
            _context(test_user, run_id),
            after_seq=1,
            is_disconnected=disconnected,
            session_factory=TrackingFactory(TestSessionLocal),
        )
    ]
    assert frames == []


async def test_sse_run_deleted_stops_polling(client, test_token, test_user):
    """G：Run 被删除后结束流，不无限轮询。"""

    run_id = await _submit(client, test_token)
    async with TestSessionLocal.begin() as db:
        await db.execute(delete(AgentRun).where(AgentRun.id == UUID(run_id)))
    tracker = TrackingFactory(TestSessionLocal)

    async def disconnected():
        return False

    frames = [
        text
        async for text in stream_service.stream_run_events(
            _context(test_user, run_id),
            after_seq=0,
            is_disconnected=disconnected,
            session_factory=tracker,
            poll_interval=0.01,
        )
    ]
    assert frames == []
    assert tracker.opened
    assert len(tracker.opened) == len(tracker.closed)


async def test_sse_client_disconnect_stops_generator(client, test_token, test_user):
    """H/J：断开后停止轮询，Session 全部释放，Run 和事件不变。"""

    run_id = await _submit(client, test_token)
    tracker = TrackingFactory(TestSessionLocal)
    checks = 0

    async def disconnected():
        nonlocal checks
        checks += 1
        return checks >= 2

    frames = [
        text
        async for text in stream_service.stream_run_events(
            _context(test_user, run_id),
            after_seq=0,
            is_disconnected=disconnected,
            session_factory=tracker,
            poll_interval=0,
        )
    ]
    assert len(frames) == 1
    assert checks >= 2
    assert tracker.opened and len(tracker.opened) == len(tracker.closed)

    detail = await client.get(f"{RUNS_URL}/{run_id}", headers=_auth(test_token))
    assert detail.json()["status"] == "queued"
    events = await client.get(f"{RUNS_URL}/{run_id}/events", headers=_auth(test_token))
    assert len(events.json()) == 1


async def test_sse_cancelled_error_propagates_and_releases_sessions(
    client, test_token, test_user
):
    """H/J：取消生成器时 CancelledError 向外传播，Session 已释放。"""

    run_id = await _submit(client, test_token)
    tracker = TrackingFactory(TestSessionLocal)
    polled = asyncio.Event()
    tracker.on_open = polled.set

    async def disconnected():
        return False

    stream = stream_service.stream_run_events(
        _context(test_user, run_id),
        after_seq=0,
        is_disconnected=disconnected,
        session_factory=tracker,
        poll_interval=0.01,
    )
    task = asyncio.create_task(stream.__anext__())
    await asyncio.wait_for(polled.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(tracker.opened) == len(tracker.closed)


async def test_sse_session_released_before_yield(client, test_token, test_user):
    """I：每轮 Session 在发送帧之前已关闭，多轮轮询不持有连接。"""

    run_id = await _submit(client, test_token)
    tracker = TrackingFactory(TestSessionLocal)

    async def disconnected():
        return False

    stream = stream_service.stream_run_events(
        _context(test_user, run_id),
        after_seq=0,
        is_disconnected=disconnected,
        session_factory=tracker,
        poll_interval=0.01,
        heartbeat_interval=0.05,
    )
    yielded = 0
    async for _ in stream:
        assert tracker.active == 0
        yielded += 1
        if yielded >= 3:
            break
    await stream.aclose()
    assert len(tracker.opened) >= 2
    assert len(tracker.opened) == len(tracker.closed)


async def test_sse_auth_session_closed_before_stream(
    client, test_token, monkeypatch, test_user
):
    """D/I：认证阶段的 Session 在首条 SSE 帧格式化之前已关闭。"""

    run_id = await _submit(client, test_token)
    await _fail(await _claim(run_id))
    tracker = TrackingFactory(TestSessionLocal)
    monkeypatch.setattr(stream_service, "get_session_factory", lambda: tracker)
    original_format = stream_service.format_event

    def tracked_format(event):
        assert len(tracker.closed) >= 1
        return original_format(event)

    monkeypatch.setattr(stream_service, "format_event", tracked_format)
    response = await client.get(_stream_url(run_id), headers=_auth(test_token))
    assert response.status_code == 200
    assert tracker.closed
    assert len(tracker.opened) == len(tracker.closed)


def test_format_event_includes_step_fields():
    """J：Step 事件 SSE payload 携带 step_id 和 step_name。"""

    run_id = UUID("00000000-0000-0000-0000-000000000001")
    step_id = UUID("00000000-0000-0000-0000-000000000002")
    event = RunEvent(
        run_id=run_id,
        seq=3,
        event_type=RunEventType.STEP_STARTED,
        status=None,
        attempt=1,
        error=None,
        step_id=step_id,
        step_name="agent",
        created_at=datetime(2026, 12, 6, 0, 0, 0),
    )

    frame = stream_service.format_event(event)
    assert frame.startswith("id: 3\nevent: run_event\ndata: ")
    data = json.loads(frame.split("data: ", 1)[1].strip())
    assert data["step_id"] == str(step_id)
    assert data["step_name"] == "agent"
    assert data["status"] is None
    assert data["run_id"] == str(run_id)
    assert data["seq"] == 3
    assert data["attempt"] == 1
    assert data["error"] is None


def test_format_event_status_event_has_null_step_fields():
    """J：status_changed 事件的 step_id/step_name 为 null，原有字段不变。"""

    event = RunEvent(
        run_id=UUID("00000000-0000-0000-0000-000000000001"),
        seq=1,
        event_type=RunEventType.STATUS_CHANGED,
        status=AgentRunStatus.QUEUED,
        attempt=0,
        error=None,
        step_id=None,
        step_name=None,
        created_at=datetime(2026, 12, 6, 0, 0, 0),
    )

    data = json.loads(stream_service.format_event(event).split("data: ", 1)[1].strip())
    assert data["step_id"] is None
    assert data["step_name"] is None
    assert data["status"] == "queued"
    assert data["event_type"] == "status_changed"
    # 旧字段之外新增的 Tool 字段保持 null，结构稳定
    assert data["tool_id"] is None
    assert data["tool_name"] is None
    assert data["success"] is None
    assert data["error_type"] is None


# ---------------------------------------------------------------------------
# 10.4 Tool 事件的 SSE payload
# ---------------------------------------------------------------------------


def test_format_event_includes_tool_fields():
    """K：三种 Tool 事件的 SSE payload 均携带 tool 字段。"""

    run_id = UUID("00000000-0000-0000-0000-000000000001")
    tool_id = UUID("00000000-0000-0000-0000-00000000000a")

    def _payload(event_type, seq, **extra):
        event = RunEvent(
            run_id=run_id,
            seq=seq,
            event_type=event_type,
            status=None,
            attempt=1,
            created_at=datetime(2026, 12, 6, 0, 0, 0),
            **extra,
        )
        frame = stream_service.format_event(event)
        assert frame.startswith(f"id: {seq}\nevent: run_event\ndata: ")
        return json.loads(frame.split("data: ", 1)[1].strip())

    started = _payload(
        RunEventType.TOOL_STARTED, 3, tool_id=tool_id, tool_name="get_ticket_tool"
    )
    assert started["event_type"] == "tool_started"
    assert started["tool_id"] == str(tool_id)
    assert started["tool_name"] == "get_ticket_tool"
    assert started["success"] is None
    assert started["error_type"] is None
    assert started["status"] is None

    completed = _payload(
        RunEventType.TOOL_COMPLETED,
        4,
        tool_id=tool_id,
        tool_name="get_ticket_tool",
        success=False,
    )
    assert completed["event_type"] == "tool_completed"
    assert completed["success"] is False

    failed = _payload(
        RunEventType.TOOL_FAILED,
        5,
        tool_id=tool_id,
        tool_name="get_ticket_tool",
        error_type="ValueError",
        error="工具执行异常，本次工具调用已中止。（ValueError）",
    )
    assert failed["event_type"] == "tool_failed"
    assert failed["error_type"] == "ValueError"
    assert failed["success"] is None
    assert failed["error"]


async def _record_tool_events(run_id, attempt=1):
    """写入一组 Tool 事件：started / completed / failed，使用不同 tool_id。"""

    first, second = uuid4(), uuid4()
    async with TestSessionLocal.begin() as db:
        await run_event_service.record_tool_event(
            db,
            UUID(run_id),
            event_type=RunEventType.TOOL_STARTED,
            attempt=attempt,
            tool_id=first,
            tool_name="get_ticket_tool",
        )
        await run_event_service.record_tool_event(
            db,
            UUID(run_id),
            event_type=RunEventType.TOOL_COMPLETED,
            attempt=attempt,
            tool_id=first,
            tool_name="get_ticket_tool",
            success=True,
        )
        await run_event_service.record_tool_event(
            db,
            UUID(run_id),
            event_type=RunEventType.TOOL_STARTED,
            attempt=attempt,
            tool_id=second,
            tool_name="create_ticket_tool",
        )
        await run_event_service.record_tool_event(
            db,
            UUID(run_id),
            event_type=RunEventType.TOOL_FAILED,
            attempt=attempt,
            tool_id=second,
            tool_name="create_ticket_tool",
            error_type="RuntimeError",
            error="工具执行异常，本次工具调用已中止。（RuntimeError）",
        )
    return first, second


async def test_sse_pushes_tool_events_in_seq_order(client, test_token):
    """L：Tool 事件与状态事件混合推送，seq 全局递增且字段完整。"""

    run_id = await _submit(client, test_token)
    run = await _claim(run_id)  # seq 1,2
    first, second = await _record_tool_events(run_id)
    await _complete(run)  # seq 7

    response = await client.get(_stream_url(run_id), headers=_auth(test_token))
    assert response.status_code == 200, response.text
    frames = [_parse(block) for block in _blocks(response.text)]

    assert [frame["id"] for frame in frames] == [1, 2, 3, 4, 5, 6, 7]
    assert [frame["data"]["event_type"] for frame in frames] == [
        "status_changed",
        "status_changed",
        "tool_started",
        "tool_completed",
        "tool_started",
        "tool_failed",
        "status_changed",
    ]
    assert frames[2]["data"]["tool_id"] == str(first)
    assert frames[3]["data"]["success"] is True
    assert frames[4]["data"]["tool_id"] == str(second)
    assert frames[5]["data"]["error_type"] == "RuntimeError"
    assert frames[5]["data"]["success"] is None
    # 历史 API 与 SSE 字段结构一致
    history = await client.get(f"{RUNS_URL}/{run_id}/events", headers=_auth(test_token))
    assert [
        (event["seq"], event["event_type"], event["tool_id"], event["success"])
        for event in history.json()
    ] == [
        (
            frame["data"]["seq"],
            frame["data"]["event_type"],
            frame["data"]["tool_id"],
            frame["data"]["success"],
        )
        for frame in frames
    ]


async def test_sse_last_event_id_resumes_after_tool_events(client, test_token):
    """L：断点续传跳过已消费的 Tool 事件，不重复推送。"""

    run_id = await _submit(client, test_token)
    run = await _claim(run_id)
    await _record_tool_events(run_id)
    await _complete(run)

    url = _stream_url(run_id)
    headers = _auth(test_token, **{"Last-Event-ID": "4"})
    frames = [
        _parse(block)
        for block in _blocks(
            (await client.get(f"{url}?after_seq=1", headers=headers)).text
        )
    ]
    assert [frame["id"] for frame in frames] == [5, 6, 7]
    assert [frame["data"]["event_type"] for frame in frames] == [
        "tool_started",
        "tool_failed",
        "status_changed",
    ]


async def test_sse_terminal_drain_includes_tool_events(client, test_token, test_user):
    """L：终态 drain 分多批补齐 Tool 事件，不跳过、不重复。"""

    run_id = await _submit(client, test_token)
    run = await _claim(run_id)
    await _record_tool_events(run_id)
    await _complete(run)

    async def disconnected():
        return False

    frames = [
        _parse(text)
        async for text in stream_service.stream_run_events(
            _context(test_user, run_id),
            after_seq=0,
            is_disconnected=disconnected,
            session_factory=TrackingFactory(TestSessionLocal),
            batch_size=2,
            poll_interval=0.01,
            heartbeat_interval=999,
        )
    ]
    assert [frame["id"] for frame in frames] == [1, 2, 3, 4, 5, 6, 7]
    tool_frames = [
        frame for frame in frames if frame["data"]["event_type"].startswith("tool_")
    ]
    assert len(tool_frames) == 4
    assert all(frame["data"]["tool_id"] for frame in tool_frames)


# ---------------------------------------------------------------------------
# 8.17 补丁：RunEvent.error 在统一响应边界脱敏，历史 API 与 SSE 结果一致
# ---------------------------------------------------------------------------

# 同时包含手机号与身份证号，且紧邻中文与标点。
PII_ERROR = "下游失败：联系电话13812345678，身份证号11010119900101123X"
PLAIN_ERROR = "模型调用超时，请稍后重试"


async def _history_events(client, token, run_id):
    """走真实历史事件 API，返回解析后的 JSON 列表。"""

    response = await client.get(f"{RUNS_URL}/{run_id}/events", headers=_auth(token))
    assert response.status_code == 200, response.text
    return response.json()


async def _sse_frames(client, token, run_id):
    """走真实 SSE 路由，返回解析后的帧列表。"""

    response = await client.get(_stream_url(run_id), headers=_auth(token))
    assert response.status_code == 200, response.text
    return [_parse(block) for block in _blocks(response.text)]


async def test_history_events_sanitize_pii_error(client, test_token):
    """1/2：历史事件 API 对手机号、身份证号脱敏，其余字段不变。"""

    run_id = await _submit(client, test_token)
    await _fail(await _claim(run_id), PII_ERROR)

    events = await _history_events(client, test_token, run_id)
    failed = [item for item in events if item["status"] == "failed"]
    assert len(failed) == 1
    event = failed[0]
    assert "13812345678" not in event["error"]
    assert "11010119900101123X" not in event["error"]
    assert event["error"].startswith("下游失败")
    assert event["event_type"] == "status_changed"
    assert event["seq"] == 3
    assert event["attempt"] == 1


async def test_sse_events_sanitize_pii_error(client, test_token):
    """3/4：SSE 推送对手机号、身份证号脱敏，帧的其他字段不变。"""

    run_id = await _submit(client, test_token)
    await _fail(await _claim(run_id), PII_ERROR)

    frames = await _sse_frames(client, test_token, run_id)
    failed = [frame["data"] for frame in frames if frame["data"]["status"] == "failed"]
    assert len(failed) == 1
    data = failed[0]
    assert "13812345678" not in data["error"]
    assert "11010119900101123X" not in data["error"]
    assert data["error"].startswith("下游失败")
    assert data["event_type"] == "status_changed"
    assert data["seq"] == 3


async def test_history_and_sse_agree_on_sanitized_error(client, test_token):
    """5：同一条错误文本在历史 API 与 SSE 中的脱敏结果完全一致。"""

    run_id = await _submit(client, test_token)
    await _fail(await _claim(run_id), PII_ERROR)

    history = {
        item["seq"]: item["error"]
        for item in await _history_events(client, test_token, run_id)
    }
    stream = {
        frame["data"]["seq"]: frame["data"]["error"]
        for frame in await _sse_frames(client, test_token, run_id)
    }
    assert history == stream
    assert "13812345678" not in stream[3]
    assert "11010119900101123X" not in stream[3]


async def test_event_error_none_and_plain_text_unchanged(client, test_token):
    """6/7：error 为 None 仍返回 null；普通错误文本保持原样可读。"""

    run_id = await _submit(client, test_token)
    await _fail(await _claim(run_id), PLAIN_ERROR)

    expected = [None, None, PLAIN_ERROR]
    history = await _history_events(client, test_token, run_id)
    assert [item["error"] for item in history] == expected
    frames = await _sse_frames(client, test_token, run_id)
    assert [frame["data"]["error"] for frame in frames] == expected


async def test_event_sanitization_keeps_raw_error_in_database_and_orm(
    client, test_token
):
    """8/9：数据库与 ORM 上的 RunEvent.error 保持原始值，只有响应对象脱敏。"""

    run_id = await _submit(client, test_token)
    await _fail(await _claim(run_id), PII_ERROR)
    await _history_events(client, test_token, run_id)
    await _sse_frames(client, test_token, run_id)

    async with TestSessionLocal() as db:
        events = await run_event_service.list_run_events(db, UUID(run_id))
        assert events[2].error == PII_ERROR
        # 构造响应对象不会改写 ORM 实例，原值仍可再次读到。
        response = RunEventResponse.model_validate(events[2])
        assert response.error != PII_ERROR
        assert events[2].error == PII_ERROR


async def test_event_sanitization_keeps_protocol_structure(client, test_token):
    """10：脱敏不改变事件顺序、SSE 帧结构与历史 API 字段集合。"""

    run_id = await _submit(client, test_token)
    await _fail(await _claim(run_id), PII_ERROR)

    frames = await _sse_frames(client, test_token, run_id)
    assert [frame["id"] for frame in frames] == [1, 2, 3]
    assert all(frame["event"] == "run_event" for frame in frames)
    assert set(frames[2]["data"]) == {
        "run_id",
        "seq",
        "event_type",
        "status",
        "attempt",
        "error",
        "step_id",
        "step_name",
        "tool_id",
        "tool_name",
        "success",
        "error_type",
        "approval_id",
        "knowledge_search_id",
        "hit_count",
        "created_at",
    }
    data = frames[2]["data"]
    assert data["run_id"] == run_id
    assert data["status"] == "failed"
    assert data["attempt"] == 1
    assert data["step_id"] is None
    assert data["tool_id"] is None
    assert data["created_at"]

    history = await _history_events(client, test_token, run_id)
    assert [item["seq"] for item in history] == [1, 2, 3]
    assert set(history[2]) == set(frames[2]["data"]) - {"run_id"}
