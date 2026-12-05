import asyncio
import logging
from collections.abc import Callable
from uuid import UUID

from langchain_core.messages import AnyMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.ticket_agent.state import TicketAgentState
from app.models.run_event import RunEvent, RunEventType
from app.services import run_event_service

logger = logging.getLogger(__name__)

# Graph 的业务节点集合：只有这些节点的 on_chain_start/on_chain_end
# 会被记录为 Step 事件；Prompt、模型内部 Runnable、条件路由等一律忽略。
BUSINESS_NODE_NAMES = frozenset({"agent", "tools", "complete", "error"})
NODE_LIFECYCLE_EVENTS = frozenset({"on_chain_start", "on_chain_end"})

# 真正的节点异常（未被节点内部捕获）向外传播时使用的安全错误信息，
# 不暴露原始异常堆栈、密钥或内部细节。
SAFE_NODE_ERROR = "节点执行异常，Agent 本次执行已中止。"

# Step 事件独立短事务的 Session 工厂类型。
EventSessionFactory = Callable[[], AsyncSession]


class StepLifecycleError(RuntimeError):
    """Step 事件生命周期协议错误：事件流不符合 start → end 的预期。"""


def _parse_step_id(event: dict) -> UUID:
    """从节点事件的 run_id 生成 step_id；协议错误不得用随机 UUID 替代。"""

    try:
        return UUID(str(event.get("run_id")))
    except (TypeError, ValueError) as exc:
        raise StepLifecycleError(
            "LangGraph 节点事件缺少合法的 run_id，无法生成 step_id。"
        ) from exc


def _is_business_node_event(event: dict) -> bool:
    """业务节点事件判定：event、metadata.langgraph_node、name 三者缺一不可。"""

    if event.get("event") not in NODE_LIFECYCLE_EVENTS:
        return False
    metadata = event.get("metadata") or {}
    node_name = metadata.get("langgraph_node")
    return node_name in BUSINESS_NODE_NAMES and event.get("name") == node_name


def _terminal_step_event(step_name: str, output) -> tuple[RunEventType, str | None]:
    """根据节点结束输出判定 Step 终态事件类型与错误信息。

    agent_node 会捕获模型异常并返回 task_status="failed"，因此 agent 的
    on_chain_end 不一定代表成功；其余节点正常结束一律记为 STEP_COMPLETED。
    """

    if (
        step_name == "agent"
        and isinstance(output, dict)
        and output.get("task_status") == "failed"
    ):
        return RunEventType.STEP_FAILED, output.get("error") or "Agent 节点执行失败。"
    return RunEventType.STEP_COMPLETED, None


async def _persist_step_event(
    event_session_factory: EventSessionFactory,
    run_id: UUID,
    attempt: int,
    step_id: UUID,
    step_name: str,
    event_type: RunEventType,
    error: str | None,
) -> RunEvent | None:
    """用独立短事务写入一条 Step 事件，离开事务上下文时自动 commit。

    attempt 使用执行开始时的快照，不动态读取当前值：Run 若在执行期间
    被取消或重试，record_step_event 的 FOR UPDATE + populate_existing
    守卫会按最新状态拒绝本次写入。Service 返回 None 表示守卫不允许写入，
    不视为数据库故障；数据库异常向上传播。
    """

    async with event_session_factory.begin() as event_db:
        return await run_event_service.record_step_event(
            event_db,
            run_id,
            event_type=event_type,
            attempt=attempt,
            step_id=step_id,
            step_name=step_name,
            error=error,
        )


def extract_agent_response(messages: list[AnyMessage]) -> str:
    """将最后一条 Agent 消息转换为 API 和 Worker 共用的纯文本结果。"""

    if not messages:
        return "Agent 未返回消息。"

    content = messages[-1].content

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        # 有的模型用内容块返回回复，这里只拼接文本块。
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


async def run_ticket_agent(
    graph,
    message: str,
    context: TicketAgentContext,
    *,
    run_id: UUID | None = None,
    attempt: int | None = None,
    event_session_factory: EventSessionFactory | None = None,
) -> TicketAgentState:
    """用调用方提供的数据库会话和用户身份执行一次工单 Agent 图。

    API 和 Worker 共用这个入口：
    - run_id 为 None：普通同步聊天，保持原有 graph.ainvoke() 行为，
      不采集 Step 事件，也不需要事件 Session 工厂。
    - run_id 不为 None：后台 Run 执行，必须提供 event_session_factory，
      用 graph.astream_events(version="v2") 采集业务节点 Step 事件，
      每条事件用独立短事务写入 run_events 表；
      函数最终返回根 Graph 的完整 TicketAgentState。
    """

    initial_state: TicketAgentState = {
        "messages": [
            HumanMessage(content=message),
        ],
        "intent": None,
        "ticket_id": None,
        "task_status": "pending",
        "error": None,
    }

    config: RunnableConfig = {"recursion_limit": 20}
    if run_id is not None:
        if event_session_factory is None or attempt is None:
            raise ValueError(
                "后台 Run 执行必须提供 attempt 和 event_session_factory。"
            )
        # 给 LangSmith Trace 附上业务 Run ID，方便从任务记录找到模型和工具调用。
        config["metadata"] = {"agent_run_id": str(run_id)}

    if run_id is None:
        # 普通同步聊天：保持原有行为，不采集 Step 事件。
        return await graph.ainvoke(
            initial_state,
            context=context,
            config=config,
        )

    # 一次节点执行的生命周期：step_id（LangGraph run_id）→ 节点名。
    # 同一个节点重复执行时每次 run_id 独立，不得用节点名称作为唯一标识。
    active_steps: dict[UUID, str] = {}
    root_output = None
    root_end_count = 0

    async def persist_step(
        step_id: UUID,
        step_name: str,
        event_type: RunEventType,
        error: str | None = None,
    ) -> RunEvent | None:
        # attempt 是执行开始时的快照，不会随 Run 状态变化而改变。
        return await _persist_step_event(
            event_session_factory,
            run_id,
            attempt,
            step_id,
            step_name,
            event_type,
            error,
        )

    try:
        async for event in graph.astream_events(
            initial_state,
            version="v2",
            context=context,
            config=config,
        ):
            # 根 Graph 结束事件：name="LangGraph" 且不属于任何业务节点。
            metadata = event.get("metadata") or {}
            if (
                event.get("event") == "on_chain_end"
                and event.get("name") == "LangGraph"
                and metadata.get("langgraph_node") is None
            ):
                root_end_count += 1
                root_output = (event.get("data") or {}).get("output")
                continue

            if not _is_business_node_event(event):
                continue

            step_id = _parse_step_id(event)
            step_name = event["name"]

            if event["event"] == "on_chain_start":
                if step_id in active_steps:
                    raise StepLifecycleError(f"Step {step_id} 重复开始。")
                await persist_step(step_id, step_name, RunEventType.STEP_STARTED)
                # 持久化成功后才登记为活动 Step。
                active_steps[step_id] = step_name
            else:
                if step_id not in active_steps:
                    raise StepLifecycleError(
                        f"Step {step_id} 没有对应的开始事件，事件流不符合预期。"
                    )
                output = (event.get("data") or {}).get("output")
                event_type, error = _terminal_step_event(step_name, output)
                await persist_step(step_id, step_name, event_type, error)
                # 持久化处理完成后才从活动集合移除。
                active_steps.pop(step_id)
    except asyncio.CancelledError:
        # 取消/超时导致的协程取消：没有实际观察到节点失败，
        # 不伪造 STEP_FAILED/STEP_COMPLETED，允许 Step 只有 started；
        # Run 本身的超时与取消状态由 Worker 原有逻辑记录。继续向上传播。
        raise
    except Exception:
        # 真正的节点异常：langgraph 1.2.24 不会发出 on_chain_error，
        # 在这里为所有未终结 Step 补写 STEP_FAILED（安全错误信息），
        # 然后保留并重新抛出原始异常，由 Worker 原有流程记录 Run 失败。
        for step_id, step_name in list(active_steps.items()):
            try:
                await persist_step(
                    step_id, step_name, RunEventType.STEP_FAILED, SAFE_NODE_ERROR
                )
            except Exception:
                # 补偿写入失败只记录日志，不吞掉、不伪造持久化成功。
                logger.exception(
                    "补偿写入 STEP_FAILED 失败：run_id=%s step_id=%s",
                    run_id,
                    step_id,
                )
        raise

    if active_steps:
        remaining = ", ".join(
            f"{name}({step_id})" for step_id, name in active_steps.items()
        )
        raise StepLifecycleError(f"事件流结束后仍有未终结的 Step：{remaining}")
    if root_end_count != 1 or root_output is None:
        raise StepLifecycleError(
            f"根 Graph 结束事件出现 {root_end_count} 次，无法取得完整最终 State。"
        )

    # 最终输出必须是根 Graph 的完整业务 State，而不是某个节点的局部 output。
    return root_output
