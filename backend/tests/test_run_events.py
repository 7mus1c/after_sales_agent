"""验证 Run 的每次状态变化都会留下可查询的事件。"""

import asyncio
from uuid import UUID

from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.core.security import create_access_token
from app.models.agent_run import AgentRun, AgentRunStatus
from app.models.run_event import RunEvent, RunEventType
from app.services import agent_run_service, run_event_service
from app.workers import agent_runs
from tests.agents.ticket_agent.conftest import FakeChatModel
from tests.fixtures.database import TestSessionLocal

RUNS_URL = "/api/v1/agent/runs"
MODEL_UNAVAILABLE = "模型服务暂时不可用，请稍后重试。"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _token_for(user):
    return create_access_token(str(user["id"]), str(user["tenant_id"]))


async def _submit(client, token, message="查询我的工单"):
    response = await client.post(
        RUNS_URL, json={"message": message}, headers=_auth(token)
    )
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


async def _claim():
    """模拟 Worker 领取任务并提交领取事务。"""

    async with TestSessionLocal.begin() as db:
        return await agent_run_service.claim_next_run(db, 30)


async def _detail(client, token, run_id):
    response = await client.get(f"{RUNS_URL}/{run_id}", headers=_auth(token))
    assert response.status_code == 200, response.text
    return response.json()


async def _events(client, token, run_id, after_seq=None):
    url = f"{RUNS_URL}/{run_id}/events"
    if after_seq is not None:
        url = f"{url}?after_seq={after_seq}"
    response = await client.get(url, headers=_auth(token))
    assert response.status_code == 200, response.text
    return response.json()


def _timeline(events):
    return [
        (event["seq"], event["status"], event["attempt"], event["error"])
        for event in events
    ]


@pytest.fixture(autouse=True)
def use_test_database(monkeypatch):
    """将 Worker 指向测试数据库，并缩短检查取消状态的间隔。"""

    monkeypatch.setattr(agent_runs, "AsyncSessionLocal", TestSessionLocal)
    monkeypatch.setattr(agent_runs, "POLL_INTERVAL", 0.02)


async def test_failed_attempt_survives_retry(client, test_token):
    """第一次尝试失败后重试成功，失败原因和时间仍能从事件里查到。

    10.3 起 Worker 通过 astream_events 采集 Step 事件：agent 与 error
    节点的生命周期事件与状态事件共享同一 seq 序列。
    """

    run_id = await _submit(client, test_token)
    run = await _claim()
    failing = FakeChatModel([RuntimeError("synthetic model failure")])
    await agent_runs.execute_run(build_ticket_agent_graph(failing), run, 30)

    model_error = "模型服务暂时不可用，请稍后重试。"

    def _full_timeline(events):
        return [
            (
                event["seq"],
                event["event_type"],
                event["status"],
                event["attempt"],
                event["error"],
            )
            for event in events
        ]

    events = await _events(client, test_token, run_id)
    assert _full_timeline(events) == [
        (1, "status_changed", "queued", 0, None),
        (2, "status_changed", "running", 1, None),
        (3, "step_started", None, 1, None),
        (4, "step_failed", None, 1, model_error),
        (5, "step_started", None, 1, None),
        (6, "step_completed", None, 1, None),
        (7, "status_changed", "failed", 1, MODEL_UNAVAILABLE),
    ]
    assert events[-1]["created_at"]

    retry = await client.post(
        f"{RUNS_URL}/{run_id}/retry",
        headers=_auth(test_token),
        json={"attempt": 1},
    )
    assert retry.status_code == 202
    # agent_runs.error 已被重试清空，事件里仍留着第一次的原因。
    assert (await _detail(client, test_token, run_id))["error"] is None
    assert _full_timeline(await _events(client, test_token, run_id)) == [
        (1, "status_changed", "queued", 0, None),
        (2, "status_changed", "running", 1, None),
        (3, "step_started", None, 1, None),
        (4, "step_failed", None, 1, model_error),
        (5, "step_started", None, 1, None),
        (6, "step_completed", None, 1, None),
        (7, "status_changed", "failed", 1, MODEL_UNAVAILABLE),
        (8, "status_changed", "queued", 1, None),
    ]

    retried = await _claim()
    assert retried.attempt == 2
    model = FakeChatModel([AIMessage(content="已处理")])
    await agent_runs.execute_run(build_ticket_agent_graph(model), retried, 30)

    events = await _events(client, test_token, run_id)
    assert _full_timeline(events) == [
        (1, "status_changed", "queued", 0, None),
        (2, "status_changed", "running", 1, None),
        (3, "step_started", None, 1, None),
        (4, "step_failed", None, 1, model_error),
        (5, "step_started", None, 1, None),
        (6, "step_completed", None, 1, None),
        (7, "status_changed", "failed", 1, MODEL_UNAVAILABLE),
        (8, "status_changed", "queued", 1, None),
        (9, "status_changed", "running", 2, None),
        (10, "step_started", None, 2, None),
        (11, "step_completed", None, 2, None),
        (12, "step_started", None, 2, None),
        (13, "step_completed", None, 2, None),
        (14, "status_changed", "completed", 2, None),
    ]
    # after_seq 从指定序号之后接着取，供之后的断线补齐使用。
    assert await _events(client, test_token, run_id, after_seq=5) == events[5:]
    assert await _events(client, test_token, run_id, after_seq=14) == []


async def test_events_are_visible_only_to_the_owner(client, test_token, test_agent):
    """未登录返回 401，同租户的其他用户看不到别人的事件。"""

    run_id = await _submit(client, test_token)
    url = f"{RUNS_URL}/{run_id}/events"
    assert (await client.get(url)).status_code == 401
    assert (
        await client.get(url, headers=_auth(_token_for(test_agent)))
    ).status_code == 404
    assert _timeline(await _events(client, test_token, run_id)) == [
        (1, "queued", 0, None)
    ]


async def test_cancel_records_event_once(client, test_token):
    """取消留下 cancelled 事件，重复取消不会追加第二条。"""

    run_id = await _submit(client, test_token)
    for _ in range(2):
        response = await client.post(
            f"{RUNS_URL}/{run_id}/cancel", headers=_auth(test_token)
        )
        assert response.status_code == 200
    assert _timeline(await _events(client, test_token, run_id)) == [
        (1, "queued", 0, None),
        (2, "cancelled", 0, None),
    ]
    assert await _claim() is None


async def test_stale_write_back_records_no_event(client, test_token):
    """Run 已被取消后，旧 Worker 的写回不生效，也不会留下 completed 事件。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    cancelled = await client.post(
        f"{RUNS_URL}/{run_id}/cancel", headers=_auth(test_token)
    )
    assert cancelled.status_code == 200

    async with TestSessionLocal.begin() as db:
        assert not await agent_run_service.complete_run(
            db, run, result="过期结果", ticket_id=None
        )
    events = await _events(client, test_token, run_id)
    # 取消本身有事件，旧 Worker 的写回没有产生虚假的 completed 事件。
    assert _timeline(events) == [
        (1, "queued", 0, None),
        (2, "running", 1, None),
        (3, "cancelled", 1, None),
    ]


async def test_rolled_back_write_back_leaves_no_event(client, test_token):
    """回滚写回事务时，本次的 completed 事件随状态消失，已提交的事件保留。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    committed = await _events(client, test_token, run_id)
    assert _timeline(committed) == [(1, "queued", 0, None), (2, "running", 1, None)]

    async def write_back_then_fail(db: AsyncSession):
        assert await agent_run_service.complete_run(
            db, run, result="不会生效的结果", ticket_id=None
        )
        # 事务内 completed 事件已经写入，回滚后它应当随状态一起消失。
        statuses = [
            event.status
            for event in await run_event_service.list_run_events(db, run_id)
        ]
        assert statuses == [
            AgentRunStatus.QUEUED,
            AgentRunStatus.RUNNING,
            AgentRunStatus.COMPLETED,
        ]
        raise RuntimeError("synthetic failure before commit")

    with pytest.raises(RuntimeError, match="synthetic failure before commit"):
        async with TestSessionLocal.begin() as db:
            await write_back_then_fail(db)

    detail = await _detail(client, test_token, run_id)
    assert detail["status"] == "running" and detail["result"] is None
    # 之前已提交的 queued / running 两条事件仍然保留。
    assert await _events(client, test_token, run_id) == committed


async def test_concurrent_writers_get_distinct_sequence_numbers(client, test_token):
    """独立会话真实并发写同一 Run：序号唯一、事件数量正确、没有丢失。"""

    run_id = await _submit(client, test_token)
    assert _timeline(await _events(client, test_token, run_id)) == [
        (1, "queued", 0, None)
    ]

    statuses = [
        AgentRunStatus.RUNNING,
        AgentRunStatus.CANCELLED,
        AgentRunStatus.COMPLETED,
    ]
    # 每个写入方用自己的会话和真实事务；屏障让它们同时抢同一行的锁。
    sessions = [TestSessionLocal() for _ in statuses]
    assert len({id(session) for session in sessions}) == len(statuses)
    started = asyncio.Event()
    arrived = 0

    async def writer(db: AsyncSession, status: AgentRunStatus):
        nonlocal arrived
        async with db:
            async with db.begin():
                arrived += 1
                if arrived == len(statuses):
                    started.set()
                await started.wait()
                locked = await db.scalar(
                    select(AgentRun.id)
                    .where(AgentRun.id == UUID(run_id))
                    .with_for_update()
                )
                assert locked == UUID(run_id)
                await run_event_service.record_status_event(
                    db, UUID(run_id), status=status, attempt=0
                )

    # 谁先拿到锁不确定，所以只断言序号集合和状态集合，不断言顺序。
    await asyncio.gather(
        *(writer(db, status) for db, status in zip(sessions, statuses))
    )

    events = await _events(client, test_token, run_id)
    assert len(events) == len(statuses) + 1
    assert sorted(event["seq"] for event in events) == list(range(1, len(statuses) + 2))
    assert sorted(event["status"] for event in events) == sorted(
        ["queued", *(status.value for status in statuses)]
    )


async def test_concurrent_cancel_and_complete_leave_one_event(client, test_token):
    """取消和完成真并发争用同一行时只有一条生效，不产生虚假事件。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    assert _timeline(await _events(client, test_token, run_id)) == [
        (1, "queued", 0, None),
        (2, "running", 1, None),
    ]

    started = asyncio.Event()
    arrived = 0

    async def cancel_via_api():
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            started.set()
        await started.wait()
        return await client.post(
            f"{RUNS_URL}/{run_id}/cancel", headers=_auth(test_token)
        )

    async def complete_via_db():
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            started.set()
        await started.wait()
        async with TestSessionLocal.begin() as db:
            return await agent_run_service.complete_run(
                db, run, result="争用结果", ticket_id=None
            )

    cancelled, completed = await asyncio.gather(cancel_via_api(), complete_via_db())
    events = await _events(client, test_token, run_id)
    assert len(events) == 3
    assert sorted(event["seq"] for event in events) == [1, 2, 3]

    if cancelled.status_code == 200:
        assert completed is False
        assert _timeline(events)[-1] == (3, "cancelled", 1, None)
        assert (await _detail(client, test_token, run_id))["status"] == "cancelled"
    else:
        assert cancelled.status_code == 409
        assert completed is True
        assert _timeline(events)[-1] == (3, "completed", 1, None)
        assert (await _detail(client, test_token, run_id))["status"] == "completed"


async def test_expire_records_failed_event_for_each_run(client, test_token):
    """多条 Run 同时超时：每条都有自己的 failed 事件，且旧 Worker 无法再写回。"""

    first_id = await _submit(client, test_token, "第一条")
    second_id = await _submit(client, test_token, "第二条")
    first = await _claim()
    second = await _claim()

    async with TestSessionLocal.begin() as db:
        await db.execute(
            update(AgentRun)
            .where(AgentRun.id.in_([UUID(first_id), UUID(second_id)]))
            .values(deadline_at=func.now())
        )
        await agent_run_service.expire_runs(db)

    expected = [
        (1, "queued", 0, None),
        (2, "running", 1, None),
        (3, "failed", 1, agent_run_service.TIMEOUT_ERROR),
    ]
    assert first.id != second.id
    for run_id in (first_id, second_id):
        assert _timeline(await _events(client, test_token, run_id)) == expected

    # 超时的尝试已失去写回资格，不会产生 completed 事件。
    async with TestSessionLocal.begin() as db:
        assert not await agent_run_service.complete_run(
            db, first, result="过期结果", ticket_id=None
        )
    assert not any(
        event["status"] == "completed"
        for event in await _events(client, test_token, first_id)
    )


async def test_concurrent_expire_scans_do_not_duplicate_events(client, test_token):
    """确定性验证 SKIP LOCKED：一条 Run 被锁住时，扫描跳过它并处理其余 Run。"""

    run_ids = [await _submit(client, test_token, f"扫描-{index}") for index in range(2)]
    locked_id = UUID(run_ids[0])
    unlocked_id = UUID(run_ids[1])
    await _claim()
    await _claim()
    async with TestSessionLocal.begin() as db:
        await db.execute(
            update(AgentRun)
            .where(AgentRun.id.in_([locked_id, unlocked_id]))
            .values(deadline_at=func.now())
        )

    # 事务 A：独立会话显式锁定第一条 Run，持有到事务 B 完成以后。
    session_a = TestSessionLocal()
    try:
        locked = await session_a.scalar(
            select(AgentRun.id).where(AgentRun.id == locked_id).with_for_update()
        )
        assert locked == locked_id

        # 事务 B：独立会话扫描。若用普通 FOR UPDATE 会一直阻塞在 A 的行锁上；
        # SKIP LOCKED 则跳过它，只处理未锁定的那条。
        async with TestSessionLocal() as db_b:
            async with db_b.begin():
                await asyncio.wait_for(
                    agent_run_service.expire_runs(db_b), timeout=5
                )

        # B 已提交而 A 仍持锁：被锁的 Run 仍是 running，另一条已经 failed。
        async with TestSessionLocal() as db_check:
            rows = (
                await db_check.execute(
                    select(AgentRun.id, AgentRun.status).where(
                        AgentRun.id.in_([locked_id, unlocked_id])
                    )
                )
            ).all()
        statuses = {row.id: row.status for row in rows}
        assert statuses[locked_id] == AgentRunStatus.RUNNING
        assert statuses[unlocked_id] == AgentRunStatus.FAILED

        # A 没有修改数据，提交即释放行锁。
        await session_a.commit()
    finally:
        await session_a.close()

    # 锁释放后再扫描一次，处理此前被跳过的那条 Run。
    async with TestSessionLocal.begin() as db:
        await agent_run_service.expire_runs(db)

    # 两条 Run 各自只有一条 failed 事件，序号连续、attempt 与错误原因正确。
    for run_id in run_ids:
        events = await _events(client, test_token, run_id)
        assert len(events) == 3
        assert _timeline(events) == [
            (1, "queued", 0, None),
            (2, "running", 1, None),
            (3, "failed", 1, agent_run_service.TIMEOUT_ERROR),
        ]

# ---------------------------------------------------------------------------
# 10.3 Step 事件：模型扩展与 record_step_event 守卫
# ---------------------------------------------------------------------------


async def test_step_events_record_lifecycle_and_share_seq(client, test_token):
    """B/C/D/E：Step 事件与状态事件共享同一 seq 序列，字段与守卫正确。

    B. step_started：status 为 NULL，step_id/step_name/attempt 正确。
    C. step_completed：与 started 使用相同 step_id，seq 全局递增。
    D. step_failed：error 正确保存，status 仍为 NULL。
    E. status_changed 与 Step 事件混合排序，seq 连续且不重复。
    """

    run_id = await _submit(client, test_token)
    await _claim()  # queued(1) + running(2)，attempt=1
    step_id = uuid4()

    async with TestSessionLocal.begin() as db:
        started = await run_event_service.record_step_event(
            db,
            UUID(run_id),
            event_type=RunEventType.STEP_STARTED,
            attempt=1,
            step_id=step_id,
            step_name="agent",
        )
        completed = await run_event_service.record_step_event(
            db,
            UUID(run_id),
            event_type=RunEventType.STEP_COMPLETED,
            attempt=1,
            step_id=step_id,
            step_name="agent",
        )

    # B. started 字段
    assert started is not None
    assert started.status is None
    assert started.step_id == step_id
    assert started.step_name == "agent"
    assert started.attempt == 1

    # C. completed 与 started 使用相同 step_id，seq 全局递增
    assert completed is not None
    assert completed.step_id == started.step_id
    assert completed.seq == started.seq + 1
    assert completed.status is None

    # D. step_failed：error 保存，status 为 NULL
    async with TestSessionLocal.begin() as db:
        failed = await run_event_service.record_step_event(
            db,
            UUID(run_id),
            event_type=RunEventType.STEP_FAILED,
            attempt=1,
            step_id=step_id,
            step_name="agent",
            error="节点执行失败",
        )
    assert failed is not None
    assert failed.error == "节点执行失败"
    assert failed.status is None

    # E. status_changed 与 Step 事件共享 seq：连续、不重复
    events = await _events(client, test_token, run_id)
    assert [event["seq"] for event in events] == [1, 2, 3, 4, 5]
    assert [(event["seq"], event["event_type"]) for event in events] == [
        (1, "status_changed"),
        (2, "status_changed"),
        (3, "step_started"),
        (4, "step_completed"),
        (5, "step_failed"),
    ]
    assert [event["status"] for event in events][:2] == ["queued", "running"]
    assert all(event["status"] is None for event in events[2:])


async def test_step_event_rejected_for_cancelled_run(client, test_token):
    """F：Run 已取消时不写入 Step 事件，返回 None。"""

    run_id = await _submit(client, test_token)
    cancelled = await client.post(
        f"{RUNS_URL}/{run_id}/cancel", headers=_auth(test_token)
    )
    assert cancelled.status_code == 200

    async with TestSessionLocal.begin() as db:
        result = await run_event_service.record_step_event(
            db,
            UUID(run_id),
            event_type=RunEventType.STEP_STARTED,
            attempt=0,
            step_id=uuid4(),
            step_name="agent",
        )
    assert result is None

    # 取消本身的事件保留，没有多余的 Step 事件。
    assert _timeline(await _events(client, test_token, run_id)) == [
        (1, "queued", 0, None),
        (2, "cancelled", 0, None),
    ]


async def test_step_event_rejected_for_attempt_mismatch(client, test_token):
    """G：attempt 与 Run 当前尝试不匹配时不写入，返回 None。"""

    run_id = await _submit(client, test_token)
    await _claim()  # attempt=1

    async with TestSessionLocal.begin() as db:
        result = await run_event_service.record_step_event(
            db,
            UUID(run_id),
            event_type=RunEventType.STEP_STARTED,
            attempt=2,  # 过期 Worker 的写入
            step_id=uuid4(),
            step_name="agent",
        )
    assert result is None

    # running 事件仍在，没有多余的 Step 事件。
    assert _timeline(await _events(client, test_token, run_id)) == [
        (1, "queued", 0, None),
        (2, "running", 1, None),
    ]


async def test_step_event_database_constraints_reject_bad_structure(client, test_token):
    """H：数据库事件结构 CHECK 是第二层保护。"""

    run_id = await _submit(client, test_token)
    await _claim()  # seq 已用到 2
    run_uuid = UUID(run_id)

    # status_changed 缺少 status → 结构 CHECK 拒绝
    with pytest.raises(IntegrityError):
        async with TestSessionLocal.begin() as db:
            db.add(
                RunEvent(
                    run_id=run_uuid,
                    seq=10,
                    event_type=RunEventType.STATUS_CHANGED,
                    status=None,
                    attempt=1,
                )
            )
            await db.flush()

    # Step 事件缺少 step_id → 结构 CHECK 拒绝
    with pytest.raises(IntegrityError):
        async with TestSessionLocal.begin() as db:
            db.add(
                RunEvent(
                    run_id=run_uuid,
                    seq=11,
                    event_type=RunEventType.STEP_STARTED,
                    status=None,
                    attempt=1,
                    step_name="agent",
                )
            )
            await db.flush()

    # Step 事件错误填写 status → 结构 CHECK 拒绝
    with pytest.raises(IntegrityError):
        async with TestSessionLocal.begin() as db:
            db.add(
                RunEvent(
                    run_id=run_uuid,
                    seq=12,
                    event_type=RunEventType.STEP_STARTED,
                    status=AgentRunStatus.RUNNING,
                    attempt=1,
                    step_id=uuid4(),
                    step_name="agent",
                )
            )
            await db.flush()

    # 以上非法写入全部被拒，合法事件不受影响。
    assert _timeline(await _events(client, test_token, run_id)) == [
        (1, "queued", 0, None),
        (2, "running", 1, None),
    ]


async def test_step_event_rejected_when_session_has_stale_run_state(client, test_token):
    """回归：Session 缓存的过期 Run 状态不得导致 Step 事件写入。

    Session A 先加载 AgentRun（身份映射缓存 status=running）；
    Session B 随后取消该 Run 并提交；Session A 再调用 record_step_event。
    SELECT FOR UPDATE + populate_existing 必须刷新缓存对象，
    看到真实的 CANCELLED 状态并拒绝写入。
    """

    run_id = await _submit(client, test_token)
    await _claim()  # running，attempt=1

    session_a = TestSessionLocal()
    try:
        # Session A：在取消之前加载 AgentRun，身份映射中缓存 RUNNING 状态。
        stale = await session_a.scalar(
            select(AgentRun).where(AgentRun.id == UUID(run_id))
        )
        assert stale is not None
        assert stale.status == AgentRunStatus.RUNNING

        # Session B：取消该 Run 并提交。
        async with TestSessionLocal.begin() as db_b:
            cancelled = await db_b.get(AgentRun, UUID(run_id))
            cancelled.status = AgentRunStatus.CANCELLED
            await run_event_service.record_status_event(
                db_b,
                UUID(run_id),
                status=AgentRunStatus.CANCELLED,
                attempt=1,
            )

        # Session A：调用 record_step_event（不人为 expire/refresh Session A）。
        # Session A 的事务由 autobegin 隐式开启，与首次加载处于同一事务上下文。
        result = await run_event_service.record_step_event(
            session_a,
            UUID(run_id),
            event_type=RunEventType.STEP_STARTED,
            attempt=1,
            step_id=uuid4(),
            step_name="agent",
        )
        assert result is None

        # populate_existing 已刷新 Session A 的缓存对象。
        assert stale.status == AgentRunStatus.CANCELLED
        await session_a.rollback()  # 释放 autobegin 事务，无写入需要提交
    finally:
        await session_a.close()

    # 事件历史没有新增 Step 事件：queued / running / cancelled。
    async with TestSessionLocal() as db:
        events = await run_event_service.list_run_events(db, UUID(run_id))
        assert [event.event_type for event in events] == [
            RunEventType.STATUS_CHANGED,
            RunEventType.STATUS_CHANGED,
            RunEventType.STATUS_CHANGED,
        ]
        assert not any(
            event.event_type in (RunEventType.STEP_STARTED, RunEventType.STEP_COMPLETED, RunEventType.STEP_FAILED)
            for event in events
        )

    # 最终 Run 状态为 CANCELLED。
    async with TestSessionLocal() as db:
        final = await db.get(AgentRun, UUID(run_id))
        assert final.status == AgentRunStatus.CANCELLED


async def test_record_event_python_validation(client, test_token):
    """record_event 的 Python 层结构校验先于数据库约束。"""

    run_id = await _submit(client, test_token)
    await _claim()
    run_uuid = UUID(run_id)

    async with TestSessionLocal.begin() as db:
        # status_changed 缺少 status
        with pytest.raises(ValueError, match="必须携带 status"):
            await run_event_service.record_event(
                db, run_uuid, event_type=RunEventType.STATUS_CHANGED, attempt=1
            )
        # Step 事件携带 status
        with pytest.raises(ValueError, match="Step 事件不能携带 status"):
            await run_event_service.record_event(
                db,
                run_uuid,
                event_type=RunEventType.STEP_STARTED,
                attempt=1,
                status=AgentRunStatus.RUNNING,
                step_id=uuid4(),
                step_name="agent",
            )
        # Step 事件缺少 step_id
        with pytest.raises(ValueError, match="必须携带 step_id"):
            await run_event_service.record_event(
                db,
                run_uuid,
                event_type=RunEventType.STEP_STARTED,
                attempt=1,
                step_name="agent",
            )
        # 未知事件类型
        with pytest.raises(ValueError, match="未知的事件类型"):
            await run_event_service.record_event(
                db, run_uuid, event_type="unknown_event", attempt=1
            )

    # 校验失败不会留下任何事件。
    assert _timeline(await _events(client, test_token, run_id)) == [
        (1, "queued", 0, None),
        (2, "running", 1, None),
    ]

async def test_events_api_returns_step_fields(client, test_token):
    """I：历史事件 API 返回 Step 事件字段；状态事件两个字段为 null。"""

    run_id = await _submit(client, test_token)
    await _claim()
    step_id = uuid4()

    async with TestSessionLocal.begin() as db:
        started = await run_event_service.record_step_event(
            db,
            UUID(run_id),
            event_type=RunEventType.STEP_STARTED,
            attempt=1,
            step_id=step_id,
            step_name="agent",
        )
    assert started is not None

    events = await _events(client, test_token, run_id)
    step_events = [e for e in events if e["event_type"].startswith("step_")]
    assert len(step_events) == 1
    assert str(step_events[0]["step_id"]) == str(step_id)
    assert step_events[0]["step_name"] == "agent"
    assert step_events[0]["status"] is None
    assert step_events[0]["attempt"] == 1

    status_events = [e for e in events if e["event_type"] == "status_changed"]
    assert status_events
    assert all(
        e["step_id"] is None and e["step_name"] is None for e in status_events
    )


# ---------------------------------------------------------------------------
# 10.4 Tool 事件：record_tool_event 与事件结构约束
# ---------------------------------------------------------------------------


async def test_tool_events_record_lifecycle_and_share_seq(client, test_token):
    """三种 Tool 事件可写入，success 三态正确，seq 与状态事件共享同一序列。"""

    run_id = await _submit(client, test_token)
    await _claim()  # queued(1) + running(2)，attempt=1
    run_uuid = UUID(run_id)
    first, second, third, fourth = uuid4(), uuid4(), uuid4(), uuid4()

    async with TestSessionLocal.begin() as db:
        started = await run_event_service.record_tool_event(
            db,
            run_uuid,
            event_type=RunEventType.TOOL_STARTED,
            attempt=1,
            tool_id=first,
            tool_name="get_ticket_tool",
        )
        completed_true = await run_event_service.record_tool_event(
            db,
            run_uuid,
            event_type=RunEventType.TOOL_COMPLETED,
            attempt=1,
            tool_id=first,
            tool_name="get_ticket_tool",
            success=True,
        )
        completed_false = await run_event_service.record_tool_event(
            db,
            run_uuid,
            event_type=RunEventType.TOOL_COMPLETED,
            attempt=1,
            tool_id=second,
            tool_name="get_ticket_tool",
            success=False,
        )
        completed_unknown = await run_event_service.record_tool_event(
            db,
            run_uuid,
            event_type=RunEventType.TOOL_COMPLETED,
            attempt=1,
            tool_id=third,
            tool_name="list_tickets_tool",
            success=None,
        )
        failed = await run_event_service.record_tool_event(
            db,
            run_uuid,
            event_type=RunEventType.TOOL_FAILED,
            attempt=1,
            tool_id=fourth,
            tool_name="create_ticket_tool",
            error_type="TimeoutError",
            error="工具执行异常，本次工具调用已中止。",
        )

    # 每条事件都成功写入，成功事件返回 ORM 对象
    events = [started, completed_true, completed_false, completed_unknown, failed]
    assert all(event is not None for event in events)

    # 统一 seq：从 3 开始连续递增，不重复
    assert [event.seq for event in events] == [3, 4, 5, 6, 7]

    # 字段：status 为 NULL，tool_id/tool_name 正确
    assert all(event.status is None for event in events)
    assert started.tool_id == completed_true.tool_id == first
    assert started.tool_name == "get_ticket_tool"
    assert started.success is None  # TOOL_STARTED 没有 success
    assert completed_true.success is True
    assert completed_false.success is False
    assert completed_unknown.success is None  # 业务结果未知
    assert failed.success is None
    assert failed.error_type == "TimeoutError"
    assert failed.error == "工具执行异常，本次工具调用已中止。"
    assert all(event.attempt == 1 for event in events)

    # 历史 API 按 seq 升序返回，Tool 字段可序列化
    payload = await _events(client, test_token, run_id)
    assert [event["seq"] for event in payload] == list(range(1, 8))
    assert [event["event_type"] for event in payload] == [
        "status_changed",
        "status_changed",
        "tool_started",
        "tool_completed",
        "tool_completed",
        "tool_completed",
        "tool_failed",
    ]
    assert payload[2]["tool_id"] == str(first)
    assert payload[2]["tool_name"] == "get_ticket_tool"
    assert payload[2]["success"] is None
    assert payload[3]["success"] is True
    assert payload[4]["success"] is False
    assert payload[5]["success"] is None
    assert payload[6]["error_type"] == "TimeoutError"
    # 状态事件不携带 Tool 字段
    assert payload[0]["tool_id"] is None and payload[0]["tool_name"] is None
    assert payload[0]["success"] is None and payload[0]["error_type"] is None


async def test_tool_event_rejected_when_run_missing(client, test_token):
    """Run 不存在时不写入 Tool 事件，返回 None。"""

    async with TestSessionLocal.begin() as db:
        result = await run_event_service.record_tool_event(
            db,
            uuid4(),
            event_type=RunEventType.TOOL_STARTED,
            attempt=1,
            tool_id=uuid4(),
            tool_name="get_ticket_tool",
        )
    assert result is None


async def test_tool_event_rejected_for_non_running_run(client, test_token):
    """Run 已终态时不写入 Tool 事件（状态守卫与 Step 事件一致）。"""

    run_id = await _submit(client, test_token)
    run = await _claim()
    async with TestSessionLocal.begin() as db:
        assert await agent_run_service.complete_run(
            db, run, result="完成", ticket_id=None
        )

    async with TestSessionLocal.begin() as db:
        result = await run_event_service.record_tool_event(
            db,
            UUID(run_id),
            event_type=RunEventType.TOOL_STARTED,
            attempt=1,
            tool_id=uuid4(),
            tool_name="get_ticket_tool",
        )
    assert result is None

    # 该 Run 只有 queued/running/completed 三条状态事件
    assert [
        event["event_type"] for event in await _events(client, test_token, run_id)
    ] == ["status_changed", "status_changed", "status_changed"]


async def test_tool_event_rejected_for_attempt_mismatch(client, test_token):
    """attempt 与 Run 当前尝试不一致时拒绝写入（旧执行不得污染新尝试）。"""

    run_id = await _submit(client, test_token)
    await _claim()  # attempt=1

    async with TestSessionLocal.begin() as db:
        result = await run_event_service.record_tool_event(
            db,
            UUID(run_id),
            event_type=RunEventType.TOOL_STARTED,
            attempt=2,
            tool_id=uuid4(),
            tool_name="get_ticket_tool",
        )
    assert result is None
    assert len(await _events(client, test_token, run_id)) == 2


async def test_tool_event_database_constraints_reject_bad_structure(
    client, test_token
):
    """数据库 CHECK 是第二层保护：Tool 专属字段不得错配。"""

    run_id = await _submit(client, test_token)
    await _claim()  # seq 已用到 2
    run_uuid = UUID(run_id)

    bad_events = [
        # tool_started 缺少 tool_id
        dict(
            event_type=RunEventType.TOOL_STARTED,
            status=None,
            tool_name="get_ticket_tool",
        ),
        # tool_started 缺少 tool_name
        dict(
            event_type=RunEventType.TOOL_STARTED,
            status=None,
            tool_id=uuid4(),
        ),
        # tool_started 携带 success
        dict(
            event_type=RunEventType.TOOL_STARTED,
            status=None,
            tool_id=uuid4(),
            tool_name="get_ticket_tool",
            success=True,
        ),
        # tool_completed 携带 error_type
        dict(
            event_type=RunEventType.TOOL_COMPLETED,
            status=None,
            tool_id=uuid4(),
            tool_name="get_ticket_tool",
            error_type="ValueError",
        ),
        # tool_failed 携带 success
        dict(
            event_type=RunEventType.TOOL_FAILED,
            status=None,
            tool_id=uuid4(),
            tool_name="get_ticket_tool",
            success=True,
        ),
        # Step 事件携带 Tool 字段
        dict(
            event_type=RunEventType.STEP_STARTED,
            status=None,
            step_id=uuid4(),
            step_name="agent",
            tool_id=uuid4(),
            tool_name="get_ticket_tool",
        ),
        # 状态事件携带 Tool 字段
        dict(
            event_type=RunEventType.STATUS_CHANGED,
            status=AgentRunStatus.RUNNING,
            tool_id=uuid4(),
            tool_name="get_ticket_tool",
        ),
    ]

    for index, payload in enumerate(bad_events):
        with pytest.raises(IntegrityError):
            async with TestSessionLocal.begin() as db:
                db.add(RunEvent(run_id=run_uuid, seq=20 + index, attempt=1, **payload))
                await db.flush()

    # 非法写入全部被拒，合法历史不受影响
    assert [event["event_type"] for event in await _events(client, test_token, run_id)] == [
        "status_changed",
        "status_changed",
    ]


async def test_record_event_python_validation_for_tool_events(client, test_token):
    """record_event 的 Python 层校验先于数据库约束。"""

    run_id = await _submit(client, test_token)
    await _claim()
    run_uuid = UUID(run_id)

    async with TestSessionLocal.begin() as db:
        # Tool 事件缺少 tool_id/tool_name
        with pytest.raises(ValueError, match="必须携带 tool_id 和 tool_name"):
            await run_event_service.record_event(
                db,
                run_uuid,
                event_type=RunEventType.TOOL_STARTED,
                attempt=1,
            )
        # Tool 事件携带 status
        with pytest.raises(ValueError, match="Tool 事件不能携带 status"):
            await run_event_service.record_event(
                db,
                run_uuid,
                event_type=RunEventType.TOOL_STARTED,
                attempt=1,
                status=AgentRunStatus.RUNNING,
                tool_id=uuid4(),
                tool_name="get_ticket_tool",
            )
        # Tool 事件携带 step 字段
        with pytest.raises(ValueError, match="Tool 事件不能携带 step_id/step_name"):
            await run_event_service.record_event(
                db,
                run_uuid,
                event_type=RunEventType.TOOL_STARTED,
                attempt=1,
                step_id=uuid4(),
                step_name="tools",
                tool_id=uuid4(),
                tool_name="get_ticket_tool",
            )
        # tool_started 携带 success
        with pytest.raises(ValueError, match="tool_started 事件不能携带"):
            await run_event_service.record_event(
                db,
                run_uuid,
                event_type=RunEventType.TOOL_STARTED,
                attempt=1,
                tool_id=uuid4(),
                tool_name="get_ticket_tool",
                success=True,
            )
        # tool_completed 携带 error_type/error
        with pytest.raises(ValueError, match="tool_completed 事件不能携带"):
            await run_event_service.record_event(
                db,
                run_uuid,
                event_type=RunEventType.TOOL_COMPLETED,
                attempt=1,
                tool_id=uuid4(),
                tool_name="get_ticket_tool",
                error_type="ValueError",
            )
        # tool_failed 携带 success
        with pytest.raises(ValueError, match="tool_failed 事件不能携带 success"):
            await run_event_service.record_event(
                db,
                run_uuid,
                event_type=RunEventType.TOOL_FAILED,
                attempt=1,
                tool_id=uuid4(),
                tool_name="get_ticket_tool",
                success=False,
            )
        # record_tool_event 不接受 Step 事件类型
        with pytest.raises(ValueError, match="record_tool_event 只允许"):
            await run_event_service.record_tool_event(
                db,
                run_uuid,
                event_type=RunEventType.STEP_STARTED,
                attempt=1,
                tool_id=uuid4(),
                tool_name="get_ticket_tool",
            )

    assert len(await _events(client, test_token, run_id)) == 2


async def test_history_api_serializes_legacy_events_without_tool_fields(
    client, test_token
):
    """历史旧记录（Tool 字段为 NULL）仍可正确序列化，不报错。"""

    run_id = await _submit(client, test_token)
    await _claim()
    step_id = uuid4()
    async with TestSessionLocal.begin() as db:
        await run_event_service.record_step_event(
            db,
            UUID(run_id),
            event_type=RunEventType.STEP_COMPLETED,
            attempt=1,
            step_id=step_id,
            step_name="agent",
        )

    payload = await _events(client, test_token, run_id)
    assert len(payload) == 3
    for event in payload[2:]:
        assert set(event) == {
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
            # RAG 扩展：知识检索事件字段对历史事件统一返回 null。
            "knowledge_search_id",
            "hit_count",
            "created_at",
        }
    assert payload[2]["tool_id"] is None
    assert payload[2]["tool_name"] is None
    assert payload[2]["success"] is None
    assert payload[2]["error_type"] is None
    assert payload[2]["knowledge_search_id"] is None
    assert payload[2]["hit_count"] is None
    assert payload[2]["step_id"] == str(step_id)


@pytest.mark.parametrize(
    "success,accepted",
    [(True, True), (False, True), (None, True), (1, False), (0, False), ("true", False)],
    ids=["true", "false", "none", "int-1", "int-0", "str-true"],
)
async def test_tool_success_requires_strict_bool(
    client, test_token, success, accepted
):
    """success 只接受 True/False/None；1、0、"true" 必须在 Python 层被拒绝。

    bool 是 int 的子类，若只用 isinstance 判断，1/0 会被当成布尔值写入，
    非法类型就只能靠数据库报错暴露。
    """

    run_id = await _submit(client, test_token)
    await _claim()
    run_uuid = UUID(run_id)

    async with TestSessionLocal.begin() as db:
        if accepted:
            event = await run_event_service.record_tool_event(
                db,
                run_uuid,
                event_type=RunEventType.TOOL_COMPLETED,
                attempt=1,
                tool_id=uuid4(),
                tool_name="get_ticket_tool",
                success=success,
            )
            assert event is not None
            # 严格相等：不接受 1/0 被当成 True/False
            assert event.success is success
        else:
            with pytest.raises(ValueError, match="success 只允许 True/False/None"):
                await run_event_service.record_event(
                    db,
                    run_uuid,
                    event_type=RunEventType.TOOL_COMPLETED,
                    attempt=1,
                    tool_id=uuid4(),
                    tool_name="get_ticket_tool",
                    success=success,
                )

    payload = await _events(client, test_token, run_id)
    assert len(payload) == 2 + (1 if accepted else 0)
    if accepted:
        assert payload[2]["success"] is success
