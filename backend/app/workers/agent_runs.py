"""独立的 Agent Run Worker，从 PostgreSQL 领取任务并保存执行结果。"""

import asyncio
import logging

from dotenv import load_dotenv
from sqlalchemy.exc import SQLAlchemyError

from app.agents.ticket_agent.application import extract_agent_response, run_ticket_agent
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.graph import build_ticket_agent_graph
from app.agents.ticket_agent.model import create_ticket_agent_model
from app.core.config import settings
from app.db.session import AsyncSessionLocal, engine
from app.models.agent_run import AgentRun
from app.services import agent_run_service
from app.services.permission_service import get_user_permissions
from app.services.user_service import get_active_user

logger = logging.getLogger(__name__)
POLL_INTERVAL = 1


async def _execute_attempt(graph, run: AgentRun) -> str | None:
    """用独立数据库会话执行一次已领取的任务，成功时提交工单与结果。

    返回字符串表示需要由外层记录的业务或 Agent 错误。返回 None 表示
    本次结果已提交，或这次尝试已失去写回资格。
    """

    async with AsyncSessionLocal() as db:
        # 账号或权限可能在等待期间发生变化，领取后按数据库里的最新配置检查。
        user = await get_active_user(db, run.user_id, run.tenant_id)
        if user is None:
            return "发起人或所属租户已停用。"
        permissions = await get_user_permissions(db, run.user_id, run.tenant_id)
        if agent_run_service.RUN_PERMISSION not in permissions:
            return "发起人无权执行 Agent Run。"

        # 工单工具先把写入留在本事务，等 Agent 执行结束后统一提交。
        context = TicketAgentContext(
            db=db,
            tenant_id=run.tenant_id,
            user_id=run.user_id,
            commit_ticket_writes=False,
        )
        # Step 事件用独立短事务写入；工单写入仍走本函数的长事务 Session。
        state = await run_ticket_agent(
            graph,
            run.message,
            context,
            run_id=run.id,
            attempt=run.attempt,
            event_session_factory=AsyncSessionLocal,
        )
        if state["task_status"] != "completed":
            return state["error"] or "Agent 执行失败。"

        ticket_id = (
            next(iter(context.ticket_ids)) if len(context.ticket_ids) == 1 else None
        )
        completed = await agent_run_service.complete_run(
            db,
            run,
            result=extract_agent_response(state["messages"]),
            ticket_id=ticket_id,
        )
        if completed:
            # 工单和成功状态一起生效。状态更新失败时，退出会话会回滚未提交的工单。
            await db.commit()
            logger.info("Agent Run %s attempt %s completed", run.id, run.attempt)
        return None


async def execute_run(graph, run: AgentRun, timeout_seconds: int) -> None:
    """执行并监控一次尝试，负责响应取消、限制执行时间和记录失败。"""

    task = asyncio.create_task(_execute_attempt(graph, run))
    try:
        async with asyncio.timeout(timeout_seconds):
            while not task.done():
                done, _ = await asyncio.wait({task}, timeout=POLL_INTERVAL)
                if not done:
                    # 监控用自己的会话，执行中的 Agent 可以继续使用原来的会话。
                    async with AsyncSessionLocal() as db:
                        if not await agent_run_service.is_running(db, run):
                            return
            error = task.result()
    except TimeoutError:
        error = agent_run_service.TIMEOUT_ERROR
    except Exception:
        logger.exception("Agent Run %s attempt %s failed", run.id, run.attempt)
        error = "Agent 执行失败，请查看服务日志。"
    finally:
        if not task.done():
            task.cancel()
        # 等执行协程退出并释放会话后，再用单独的事务记录失败。
        await asyncio.gather(task, return_exceptions=True)

    if error is not None:
        async with AsyncSessionLocal.begin() as db:
            failed = await agent_run_service.fail_run(db, run, error)
        if failed:
            logger.info("Agent Run %s attempt %s failed", run.id, run.attempt)


async def serve() -> None:
    """初始化 Agent 图，循环扫描超时记录并领取新任务，每次执行一条。"""

    graph = build_ticket_agent_graph(create_ticket_agent_model())
    timeout_seconds = settings.AGENT_RUN_TIMEOUT_SECONDS
    logger.info("Agent Run Worker started")
    try:
        while True:
            try:
                async with AsyncSessionLocal.begin() as db:
                    await agent_run_service.expire_runs(db)
                    run = await agent_run_service.claim_next_run(db, timeout_seconds)
                # 退出 begin 块时已提交领取事务，执行模型期间无需持有领取时的行锁。
                if run is not None:
                    logger.info("Agent Run %s attempt %s running", run.id, run.attempt)
                    await execute_run(graph, run, timeout_seconds)
                    continue
            except SQLAlchemyError:
                logger.exception("Agent Run Worker database operation failed")
            await asyncio.sleep(POLL_INTERVAL)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    load_dotenv()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    engine.echo = False
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
