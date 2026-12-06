"""ToolExecution 事务内幂等：唯一副作用、并发去重与一起回滚。"""

import asyncio

import pytest
from sqlalchemy import func, select

from app.models import AgentRun, Ticket, ToolExecution
from app.models.agent_run import AgentRunStatus
from app.schemas.ticket import TicketCreate, TicketUpdate
from app.services import ticket_service, tool_execution_service

from tests.fixtures.database import TestSessionLocal


async def _run(test_user) -> AgentRun:
    async with TestSessionLocal() as db:
        run = AgentRun(
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
            message="工具幂等",
            status=AgentRunStatus.RUNNING,
            attempt=1,
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)
        return run


def _create_action(test_user, title: str):
    async def action(db, arguments, commit):
        ticket = await ticket_service.create_ticket(
            db=db,
            tenant_id=test_user["tenant_id"],
            customer_id=test_user["id"],
            data=TicketCreate(
                title=title,
                description="合成测试输入",
                priority="medium",
            ),
            commit=commit,
        )
        return {"success": True, "ticket": {"id": str(ticket.id)}}

    return action


async def _ticket_count(tenant_id) -> int:
    async with TestSessionLocal() as db:
        return await db.scalar(
            select(func.count())
            .select_from(Ticket)
            .where(Ticket.tenant_id == tenant_id)
        )


async def _execution_count(run_id) -> int:
    async with TestSessionLocal() as db:
        return await db.scalar(
            select(func.count())
            .select_from(ToolExecution)
            .where(ToolExecution.run_id == run_id)
        )


async def test_create_ticket_runs_once_and_replays_result(test_user):
    run = await _run(test_user)
    action = _create_action(test_user, "只创建一次")

    async with TestSessionLocal() as db:
        first = await tool_execution_service.execute_once(
            db,
            tenant_id=test_user["tenant_id"],
            run_id=run.id,
            attempt=1,
            tool_call_id="tc-create-1",
            tool_name="create_ticket_tool",
            arguments={"title": "只创建一次"},
            action=action,
        )
        await db.commit()

    # 相同 tool_call_id 再次执行：直接返回持久化结果。
    async with TestSessionLocal() as db:
        second = await tool_execution_service.execute_once(
            db,
            tenant_id=test_user["tenant_id"],
            run_id=run.id,
            attempt=1,
            tool_call_id="tc-create-1",
            tool_name="create_ticket_tool",
            arguments={"title": "不同参数不应生效"},
            action=_create_action(test_user, "第二次不应创建"),
        )
        await db.commit()

    assert first == second
    assert await _ticket_count(test_user["tenant_id"]) == 1
    assert await _execution_count(run.id) == 1


async def test_concurrent_duplicate_call_produces_single_side_effect(test_user):
    run = await _run(test_user)

    async def call(title: str):
        async with TestSessionLocal() as db:
            result = await tool_execution_service.execute_once(
                db,
                tenant_id=test_user["tenant_id"],
                run_id=run.id,
                attempt=1,
                tool_call_id="tc-concurrent",
                tool_name="create_ticket_tool",
                arguments={"title": title},
                action=_create_action(test_user, title),
            )
            await db.commit()
            return result

    results = await asyncio.gather(call("并发 A"), call("并发 B"))

    assert results[0] == results[1]
    assert await _ticket_count(test_user["tenant_id"]) == 1
    assert await _execution_count(run.id) == 1


async def test_status_change_replay_does_not_repeat_transition(test_agent):
    run = await _run(test_agent)
    async with TestSessionLocal() as db:
        ticket = await ticket_service.create_ticket(
            db=db,
            tenant_id=test_agent["tenant_id"],
            customer_id=test_agent["id"],
            data=TicketCreate(
                title="状态流转", description="合成输入", priority="medium"
            ),
            commit=True,
        )
        ticket_id = ticket.id

    async def action(db, arguments, commit):
        changed = await ticket_service.change_ticket_status(
            db=db,
            tenant_id=test_agent["tenant_id"],
            ticket_id=ticket_id,
            new_status="in_progress",
            requester_id=test_agent["id"],
            commit=commit,
        )
        return {"success": True, "status": changed.status}

    async with TestSessionLocal() as db:
        first = await tool_execution_service.execute_once(
            db,
            tenant_id=test_agent["tenant_id"],
            run_id=run.id,
            attempt=1,
            tool_call_id="tc-status",
            tool_name="change_ticket_status_tool",
            arguments={"new_status": "in_progress"},
            action=action,
        )
        await db.commit()

    async with TestSessionLocal() as db:
        # 如果重放真的再执行一次，open → in_progress 之后的同状态流转会报错。
        second = await tool_execution_service.execute_once(
            db,
            tenant_id=test_agent["tenant_id"],
            run_id=run.id,
            attempt=1,
            tool_call_id="tc-status",
            tool_name="change_ticket_status_tool",
            arguments={"new_status": "in_progress"},
            action=action,
        )
        await db.commit()

    assert first == second == {"success": True, "status": "in_progress"}
    async with TestSessionLocal() as db:
        stored = await db.get(Ticket, ticket_id)
        assert stored.status == "in_progress"


async def test_update_ticket_replay_uses_cached_output(test_agent):
    run = await _run(test_agent)
    async with TestSessionLocal() as db:
        ticket = await ticket_service.create_ticket(
            db=db,
            tenant_id=test_agent["tenant_id"],
            customer_id=test_agent["id"],
            data=TicketCreate(
                title="原标题", description="合成输入", priority="medium"
            ),
            commit=True,
        )
        ticket_id = ticket.id

    def update_action(new_title: str):
        async def action(db, arguments, commit):
            updated = await ticket_service.update_ticket(
                db=db,
                tenant_id=test_agent["tenant_id"],
                ticket_id=ticket_id,
                data=TicketUpdate(title=new_title),
                requester_id=test_agent["id"],
                commit=commit,
            )
            return {"success": True, "title": updated.title}

        return action

    async with TestSessionLocal() as db:
        await tool_execution_service.execute_once(
            db,
            tenant_id=test_agent["tenant_id"],
            run_id=run.id,
            attempt=1,
            tool_call_id="tc-update",
            tool_name="update_ticket_tool",
            arguments={"title": "第一次标题"},
            action=update_action("第一次标题"),
        )
        await db.commit()

    async with TestSessionLocal() as db:
        replay = await tool_execution_service.execute_once(
            db,
            tenant_id=test_agent["tenant_id"],
            run_id=run.id,
            attempt=1,
            tool_call_id="tc-update",
            tool_name="update_ticket_tool",
            arguments={"title": "第二次标题"},
            action=update_action("第二次标题"),
        )
        await db.commit()

    assert replay == {"success": True, "title": "第一次标题"}
    async with TestSessionLocal() as db:
        stored = await db.get(Ticket, ticket_id)
        assert stored.title == "第一次标题"


async def test_transaction_failure_rolls_back_ticket_and_execution(test_user):
    run = await _run(test_user)

    async def failing_action(db, arguments, commit):
        await ticket_service.create_ticket(
            db=db,
            tenant_id=test_user["tenant_id"],
            customer_id=test_user["id"],
            data=TicketCreate(
                title="应被回滚",
                description="合成输入",
                priority="medium",
            ),
            commit=commit,
        )
        raise RuntimeError("写入后事务失败")

    async with TestSessionLocal() as db:
        with pytest.raises(RuntimeError):
            await tool_execution_service.execute_once(
                db,
                tenant_id=test_user["tenant_id"],
                run_id=run.id,
                attempt=1,
                tool_call_id="tc-rollback",
                tool_name="create_ticket_tool",
                arguments={"title": "应被回滚"},
                action=failing_action,
            )
        await db.rollback()

    # 工单与 ToolExecution 一起回滚，重试仍有干净状态。
    assert await _ticket_count(test_user["tenant_id"]) == 0
    assert await _execution_count(run.id) == 0
