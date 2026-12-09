import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from uuid import UUID

import langsmith as ls
from langchain_core.messages import AnyMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.complaint_triage.routing import classify_complaint_request
from app.agents.complaint_triage.supervisor import run_complaint_triage
from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.agents.checkpoint_fence import (
    bind_checkpoint_fence,
    reset_checkpoint_fence,
)
from app.agents.ticket_agent.state import TicketAgentState
from app.agents.ticket_agent.tool_call_binding import TOOL_CALL_ID_METADATA_KEY
from app.agents.ticket_agent.tools import ALL_TOOLS
from app.core.config import settings
from app.models.model_call import ModelCallStatus
from app.models.run_event import RunEvent, RunEventType
from app.models.tool_execution import ToolExecution
from app.observability.metrics import record_model_call, record_tool_call
from app.observability.tracing import end_span, get_tracer, set_span_attributes
from app.services import model_call_service, run_event_service

logger = logging.getLogger(__name__)

# Graph 的业务节点集合：只有这些节点的 on_chain_start/on_chain_end
# 会被记录为 Step 事件；Prompt、模型内部 Runnable、条件路由等一律忽略。
BUSINESS_NODE_NAMES = frozenset({"agent", "tools", "complete", "error"})
NODE_LIFECYCLE_EVENTS = frozenset({"on_chain_start", "on_chain_end"})

# 业务工具白名单直接由真实工具列表生成，避免与工具注册失去同步。
BUSINESS_TOOL_NAMES = frozenset(tool.name for tool in ALL_TOOLS)
TOOL_LIFECYCLE_EVENTS = frozenset({"on_tool_start", "on_tool_end", "on_tool_error"})

# 模型调用生命周期的统计事件：与 Step/Tool 事件分开，只用于 token 与耗时统计。
MODEL_LIFECYCLE_EVENTS = frozenset(
    {"on_chat_model_start", "on_chat_model_end", "on_chat_model_error"}
)

# 真正的节点异常（未被节点内部捕获）向外传播时使用的安全错误信息，
# 不暴露原始异常堆栈、密钥或内部细节。
SAFE_NODE_ERROR = "节点执行异常，Agent 本次执行已中止。"

# 工具异常的安全错误文案与长度上限：不保存异常原文，避免泄漏敏感数据。
SAFE_TOOL_ERROR = "工具执行异常，本次工具调用已中止。"
TOOL_ERROR_MAX_LENGTH = 200
_TOOL_ERROR_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,99}$")

# Step 事件独立短事务的 Session 工厂类型。
EventSessionFactory = Callable[[], AsyncSession]


class StepLifecycleError(RuntimeError):
    """Step 事件生命周期协议错误：事件流不符合 start → end 的预期。"""


class ToolLifecycleError(RuntimeError):
    """Tool 事件生命周期协议错误：事件流不符合 start → end/error 的预期。"""


def _parse_step_id(event: dict) -> UUID:
    """从节点事件的 run_id 生成 step_id；协议错误不得用随机 UUID 替代。"""

    try:
        return UUID(str(event.get("run_id")))
    except (TypeError, ValueError) as exc:
        raise StepLifecycleError(
            "LangGraph 节点事件缺少合法的 run_id，无法生成 step_id。"
        ) from exc


def _parse_tool_id(event: dict) -> UUID:
    """从工具 Runnable 事件的 run_id 生成 tool_id；协议错误不做随机替代。"""

    try:
        return UUID(str(event.get("run_id")))
    except (TypeError, ValueError) as exc:
        raise ToolLifecycleError(
            "LangGraph 工具事件缺少合法的 run_id，无法生成 tool_id。"
        ) from exc


def _is_business_node_event(event: dict) -> bool:
    """业务节点事件判定：event、metadata.langgraph_node、name 三者缺一不可。"""

    if event.get("event") not in NODE_LIFECYCLE_EVENTS:
        return False
    metadata = event.get("metadata") or {}
    node_name = metadata.get("langgraph_node")
    return node_name in BUSINESS_NODE_NAMES and event.get("name") == node_name


def _is_business_tool_event(event: dict) -> bool:
    """业务工具事件判定：工具名必须在白名单内，且确实由 tools 节点执行。

    不能只看 metadata：同名 Runnable 也可能在别的节点被调用。
    """

    if event.get("event") not in TOOL_LIFECYCLE_EVENTS:
        return False
    if event.get("name") not in BUSINESS_TOOL_NAMES:
        return False
    metadata = event.get("metadata") or {}
    return metadata.get("langgraph_node") == "tools"


def _parse_tool_success(output, tool_name: str) -> bool | None:
    """从 ToolMessage.content 的 JSON 解析业务 success。

    探针确认：on_tool_end 的 data.output 是 ToolMessage，content 为 JSON 字符串。
    - 合法且 success 是 bool → 保存 True/False；
    - 结构不符合预期 → 返回 None 并记录可诊断日志（不保存、不打印内容）；
    - 解析失败不得把正常结束改判为 TOOL_FAILED。
    """

    content = getattr(output, "content", None)
    if isinstance(content, list):
        # 内容块形式：只拼接文本块，忽略其他块类型。
        content = "".join(
            item["text"]
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        )

    if not isinstance(content, str):
        logger.warning(
            "工具 %s 的结束事件没有可解析的文本输出，success 记为未知。", tool_name
        )
        return None
    try:
        payload = json.loads(content)
    except (TypeError, ValueError):
        logger.warning(
            "工具 %s 的输出不是合法 JSON，success 记为未知。", tool_name
        )
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("success"), bool):
        logger.warning(
            "工具 %s 的输出缺少布尔 success 字段，success 记为未知。", tool_name
        )
        return None
    return payload["success"]


def _safe_tool_error_type(raw_error) -> str:
    """把工具异常折算为安全的错误类型名，不保留可能含敏感内容的异常文本。"""

    candidate = type(raw_error).__name__ if isinstance(raw_error, BaseException) else raw_error
    if isinstance(candidate, str) and _TOOL_ERROR_TYPE_RE.match(candidate):
        return candidate[:100]
    return "ToolExecutionError"


def _safe_tool_error_message(error_type: str) -> str:
    """工具异常的 error 文案：固定安全前缀 + 已校验的错误类型，长度受限。"""

    return f"{SAFE_TOOL_ERROR}（{error_type}）"[:TOOL_ERROR_MAX_LENGTH]


def _log_incomplete_tools(run_id: UUID | None, active_tools: dict[UUID, str]) -> None:
    """事件流结束/异常/取消时仍有未终结 Tool：只记录诊断信息并清理，不伪造事件。"""

    if not active_tools:
        return
    logger.warning(
        "Tool 生命周期不完整（缺少 on_tool_end/on_tool_error）：run_id=%s tools=%s",
        run_id,
        ", ".join(f"{name}({tool_id})" for tool_id, name in active_tools.items()),
    )
    active_tools.clear()


def _start_lifecycle_span(name: str, attributes: dict) -> object | None:
    """为节点/模型/工具创建生命周期 Span；失败返回 None，不影响执行。"""

    try:
        span_object = get_tracer().start_span(name)
    except Exception:  # noqa: BLE001 - 观测失败不得影响 Agent
        return None
    set_span_attributes(span_object, **attributes)
    return span_object


def _end_open_spans(*mappings: dict) -> None:
    """异常/取消时结束尚未收尾的 Span，避免悬挂。"""

    for mapping in mappings:
        for key in list(mapping.keys()):
            entry = mapping.pop(key)
            span_object = entry[0] if isinstance(entry, tuple) else entry
            end_span(span_object)


def _model_provider(event: dict) -> str:
    """从 LangChain 事件 Metadata 读取模型 Provider，缺省为 deepseek。"""

    metadata = event.get("metadata") or {}
    provider = metadata.get("ls_provider")
    return str(provider)[:60] if provider else "deepseek"


def _finish_model_span(
    active_model_spans: dict[str, tuple],
    call_id: str,
    *,
    status: str,
    provider: str,
    model_name: str | None,
    tokens: tuple[int, int, int] | None = None,
    error_type: str | None = None,
) -> None:
    """结束一次模型调用 Span，并记录调用次数、耗时与 Token 指标。"""

    entry = active_model_spans.pop(call_id, None)
    duration = None
    span_object = None
    if entry is not None:
        span_object, started_at = entry
        duration = time.perf_counter() - started_at

    attributes = {
        "status": status,
        "provider": provider,
        "model": model_name,
        "error_type": error_type,
    }
    if tokens is not None:
        prompt_tokens, completion_tokens, total_tokens = tokens
        attributes.update(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
        )
    set_span_attributes(span_object, **attributes)
    end_span(span_object)
    record_model_call(
        provider=provider,
        model=model_name or "unknown",
        status=status,
        duration_seconds=duration,
        tokens=tokens,
    )


async def _lookup_tool_execution_id(
    session_factory: EventSessionFactory | None,
    run_id: UUID | None,
    attempt: int | None,
    tool_call_id: str | None,
) -> str | None:
    """按 tool_call_id 读取 ToolExecution ID，仅用于 Span 属性。"""

    if (
        session_factory is None
        or run_id is None
        or attempt is None
        or not tool_call_id
    ):
        return None
    try:
        async with asyncio.timeout(1.0):
            async with session_factory() as db:
                execution_id = await db.scalar(
                    select(ToolExecution.id).where(
                        ToolExecution.run_id == run_id,
                        ToolExecution.attempt == attempt,
                        ToolExecution.tool_call_id == tool_call_id,
                    )
                )
        return str(execution_id) if execution_id is not None else None
    except Exception:  # noqa: BLE001 - 观测查询失败不影响工具结果
        return None


async def _finish_tool_span(
    active_tool_spans: dict[UUID, tuple],
    tool_id: UUID,
    *,
    tool_name: str,
    status: str,
    session_factory: EventSessionFactory | None,
    run_id: UUID | None,
    attempt: int | None,
    tool_call_id: str | None,
    error_type: str | None = None,
) -> None:
    """结束一次工具 Span，并记录耗时、执行 ID 与调用结果指标。"""

    entry = active_tool_spans.pop(tool_id, None)
    duration = None
    span_object = None
    if entry is not None:
        span_object, started_at = entry
        duration = time.perf_counter() - started_at

    execution_id = await _lookup_tool_execution_id(
        session_factory, run_id, attempt, tool_call_id
    )
    set_span_attributes(
        span_object,
        status=status,
        tool_execution_id=execution_id,
        error_type=error_type,
    )
    end_span(span_object)
    record_tool_call(
        tool_name=tool_name, status=status, duration_seconds=duration
    )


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
    execution_token: int | None = None,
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
            execution_token=execution_token,
        )


def _tool_event_key(
    run_id: UUID, attempt: int, tool_id: UUID, event_type: RunEventType
) -> str:
    """兼容入口：实际逻辑统一由 run_event_service.tool_event_key 提供。"""

    return run_event_service.tool_event_key(run_id, attempt, tool_id, event_type)


async def _persist_tool_event(
    event_session_factory: EventSessionFactory,
    run_id: UUID,
    attempt: int,
    tool_id: UUID,
    tool_name: str,
    event_type: RunEventType,
    *,
    success: bool | None = None,
    error_type: str | None = None,
    error: str | None = None,
    execution_token: int | None = None,
) -> RunEvent | None:
    """用独立短事务写入一条 Tool 事件（带稳定逻辑键）。

    有副作用的工具会在业务事务内先写入同一逻辑键的事件；这里的写入
    命中唯一约束后直接忽略，只作为只读工具与事务外场景的补充。
    """

    async with event_session_factory.begin() as event_db:
        return await run_event_service.record_logical_event(
            event_db,
            run_id,
            event_type=event_type,
            attempt=attempt,
            logical_event_key=_tool_event_key(
                run_id, attempt, tool_id, event_type
            ),
            tool_id=tool_id,
            tool_name=tool_name,
            success=success,
            error_type=error_type,
            error=error,
            execution_token=execution_token,
        )


def _is_business_model_event(event: dict) -> bool:
    """只统计业务节点内发起的模型调用，忽略其他 Runnable 的嵌套模型。"""

    if event.get("event") not in MODEL_LIFECYCLE_EVENTS:
        return False
    metadata = event.get("metadata") or {}
    return metadata.get("langgraph_node") in BUSINESS_NODE_NAMES


def _model_call_identity(event: dict) -> tuple[str, str | None, str | None] | None:
    """返回 (call_id, model_name, node_name)；缺少 run_id 时返回 None。"""

    call_id = event.get("run_id")
    if call_id is None or not str(call_id):
        return None
    metadata = event.get("metadata") or {}
    model_name = metadata.get("ls_model_name") or event.get("name")
    return str(call_id), model_name, metadata.get("langgraph_node")


async def _persist_model_started(
    event_session_factory: EventSessionFactory,
    tenant_id: UUID,
    run_id: UUID,
    attempt: int,
    *,
    call_id: str,
    model_name: str | None,
    node_name: str | None,
    execution_token: int | None,
) -> None:
    """用独立短事务写入模型调用开始；失败只记录日志，不影响 Agent 执行。"""

    try:
        async with event_session_factory.begin() as event_db:
            await model_call_service.record_started(
                event_db,
                run_id,
                attempt,
                tenant_id=tenant_id,
                call_id=call_id,
                model_name=model_name,
                node_name=node_name,
                execution_token=execution_token,
            )
    except Exception:  # noqa: BLE001 - 统计失败不得中断 Agent
        logger.exception("写入模型调用开始记录失败：run_id=%s", run_id)


async def _persist_model_finished(
    event_session_factory: EventSessionFactory,
    tenant_id: UUID,
    run_id: UUID,
    attempt: int,
    *,
    call_id: str,
    status: ModelCallStatus,
    tokens: tuple[int, int, int] | None,
    error_type: str | None,
    model_name: str | None,
    node_name: str | None,
    execution_token: int | None,
) -> None:
    """用独立短事务写入模型调用结束与真实 usage。"""

    try:
        async with event_session_factory.begin() as event_db:
            await model_call_service.record_finished(
                event_db,
                run_id,
                attempt,
                tenant_id=tenant_id,
                call_id=call_id,
                status=status,
                tokens=tokens,
                error_type=error_type,
                model_name=model_name,
                node_name=node_name,
                execution_token=execution_token,
            )
    except Exception:  # noqa: BLE001 - 统计失败不得中断 Agent
        logger.exception("写入模型调用结束记录失败：run_id=%s", run_id)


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


def _trace_architecture(
    message: str,
    resume: dict | None,
    continue_from_checkpoint: bool,
) -> str:
    """Trace 上标注本次执行走的架构路径（仅用于可观测性，不参与业务判断）。"""

    if resume is not None or continue_from_checkpoint:
        return "single_agent"
    if not settings.COMPLAINT_TRIAGE_ENABLED:
        return "single_agent"
    return (
        "multi_agent"
        if classify_complaint_request(message).should_triage
        else "single_agent"
    )


def _agent_trace_metadata(
    run_id: UUID | None, attempt: int | None, architecture: str
) -> dict:
    """父 Run 的 Trace Metadata：只放业务标识与版本，不放密钥/令牌/隐私。"""

    metadata: dict = {
        "agent_component": "ticket_agent",
        "agent_name": "ticket_agent",
        "architecture": architecture,
        "protocol_version": settings.COMPLAINT_TRIAGE_PROTOCOL_VERSION,
    }
    if run_id is not None:
        metadata["agent_run_id"] = str(run_id)
    if attempt is not None:
        metadata["agent_attempt"] = attempt
    return metadata


def _trace_inputs(
    run_id: UUID | None,
    attempt: int | None,
    architecture: str,
    message: str,
    resume: dict | None,
    continue_from_checkpoint: bool,
) -> dict:
    """Trace 输入只保留元信息，避免把客户消息原文发往外部追踪服务。"""

    return {
        "agent_run_id": str(run_id) if run_id is not None else None,
        "agent_attempt": attempt,
        "architecture": architecture,
        "message_length": len(message),
        "resume": resume is not None,
        "continue_from_checkpoint": continue_from_checkpoint,
    }


def _trace_outputs(state: TicketAgentState) -> dict:
    """Trace 输出只保留状态标识，避免上传完整对话与研判证据正文。"""

    return {
        "task_status": state.get("task_status"),
        "complaint_triage_status": state.get("complaint_triage_status"),
        "message_count": len(state.get("messages") or []),
    }


async def _maybe_run_complaint_triage(
    message: str,
    context: TicketAgentContext,
    *,
    resume: dict | None,
    continue_from_checkpoint: bool,
    triage_model=None,
    triage_runner=None,
) -> tuple[dict | None, str]:
    """复杂投诉研判入口。

    只有确定性路由判定为复杂投诉时才启动 Deep Agents；
    普通查询、物流查询、简单政策咨询与简单投诉保持原有单 Agent 路径。
    审批恢复或从 Checkpoint 继续时不再重复研判。
    """

    if resume is not None or continue_from_checkpoint:
        return None, "skipped_resume"
    if not settings.COMPLAINT_TRIAGE_ENABLED:
        return None, "skipped_disabled"

    decision = classify_complaint_request(message)
    if not decision.should_triage:
        return None, decision.status

    runner = triage_runner or run_complaint_triage
    try:
        report = await runner(message, context, model=triage_model)
    except Exception:  # noqa: BLE001 - 研判失败不得让整个 Run 失败
        logger.exception("复杂投诉研判异常，已降级为单 Agent 回答。")
        return None, "failed"
    if not isinstance(report, dict):
        return None, "failed"
    return report, str(report.get("status") or "failed")


async def run_ticket_agent(
    graph,
    message: str,
    context: TicketAgentContext,
    *,
    run_id: UUID | None = None,
    attempt: int | None = None,
    event_session_factory: EventSessionFactory | None = None,
    thread_id: str | None = None,
    resume: dict | None = None,
    continue_from_checkpoint: bool = False,
    triage_model=None,
    triage_runner=None,
) -> TicketAgentState:
    """工单 Agent 执行入口：所有内部 Runnable 共享同一条 LangSmith Trace。

    这里显式开一个父 Run，让「复杂投诉研判 Supervisor」与原 Ticket Agent 图
    成为同一棵调用树的两个子节点。否则两者都各自创建根 Trace，LangSmith 中
    无法看到完整的多 Agent 调用树。

    只传递安全的 Trace 输入/输出（长度与业务标识），不把消息原文、
    数据库 Session、Checkpointer 或模型对象写入 Trace。
    """

    architecture = _trace_architecture(message, resume, continue_from_checkpoint)
    # 同步聊天入口没有显式 Run，但 Context 可能携带；两者取其一，保证
    # Trace Metadata 始终能定位到 Run 与 Attempt。
    trace_run_id = run_id if run_id is not None else getattr(context, "run_id", None)
    trace_attempt = attempt if attempt is not None else getattr(context, "attempt", None)
    async with ls.trace(
        "ticket_agent",
        "chain",
        inputs=_trace_inputs(
            trace_run_id,
            trace_attempt,
            architecture,
            message,
            resume,
            continue_from_checkpoint,
        ),
        metadata=_agent_trace_metadata(trace_run_id, trace_attempt, architecture),
    ) as trace_run:
        state = await _run_ticket_agent(
            graph,
            message,
            context,
            run_id=run_id,
            attempt=attempt,
            event_session_factory=event_session_factory,
            thread_id=thread_id,
            resume=resume,
            continue_from_checkpoint=continue_from_checkpoint,
            triage_model=triage_model,
            triage_runner=triage_runner,
        )
        trace_run.end(outputs=_trace_outputs(state))
        return state


async def _run_ticket_agent(
    graph,
    message: str,
    context: TicketAgentContext,
    *,
    run_id: UUID | None = None,
    attempt: int | None = None,
    event_session_factory: EventSessionFactory | None = None,
    thread_id: str | None = None,
    resume: dict | None = None,
    continue_from_checkpoint: bool = False,
    triage_model=None,
    triage_runner=None,
) -> TicketAgentState:
    """用调用方提供的数据库会话和用户身份执行一次工单 Agent 图。

    API 和 Worker 共用这个入口：
    - run_id 为 None：普通同步聊天，保持原有 graph.ainvoke() 行为，
      不采集 Step 事件，也不需要事件 Session 工厂。
    - run_id 不为 None：后台 Run 执行，必须提供 event_session_factory，
      用 graph.astream_events(version="v2") 采集业务节点 Step 事件，
      每条事件用独立短事务写入 run_events 表；
      函数最终返回根 Graph 的完整 TicketAgentState。
    - resume 不为 None：审批恢复，用 Command(resume=...) 从原 thread_id
      继续执行，不重新创建 Run。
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

    # 复杂投诉研判在进入原 Agent 图之前完成：结果只以结构化摘要进入 State，
    # 普通请求不触发任何多 Agent 调用。
    triage_report, triage_status = await _maybe_run_complaint_triage(
        message,
        context,
        resume=resume,
        continue_from_checkpoint=continue_from_checkpoint,
        triage_model=triage_model,
        triage_runner=triage_runner,
    )
    initial_state["complaint_triage"] = triage_report
    initial_state["complaint_triage_status"] = triage_status
    if triage_report is not None:
        initial_state["intent"] = "complaint_triage"

    config: RunnableConfig = {"recursion_limit": 20}
    if thread_id is not None:
        # Checkpoint 线程由 Worker 按 Run + attempt 生成，不接受用户输入。
        config["configurable"] = {"thread_id": thread_id}
    if run_id is not None:
        if event_session_factory is None or attempt is None:
            raise ValueError(
                "后台 Run 执行必须提供 attempt 和 event_session_factory。"
            )
        # 给 LangSmith Trace 附上业务 Run ID / Attempt 与组件名，
        # 方便从任务记录定位完整调用树（含多 Agent 子图）。
        config["metadata"] = {
            "agent_run_id": str(run_id),
            "agent_attempt": attempt,
            "agent_component": "ticket_agent",
        }
        # 事件流会对 on_tool_start 登记 tool_call_id → tool_id；
        # 工具事务可以等待该登记，确保并发调用各取各的 tool_id。
        context.event_stream_active = True

    if run_id is None:
        # 普通同步聊天：保持原有行为，不采集 Step 事件。
        return await graph.ainvoke(
            initial_state,
            context=context,
            config=config,
        )

    # 恢复执行使用 Command，从 checkpoint 里的中断位置继续；
    # continue_from_checkpoint 用于上次恢复在后续节点失败后的重试（输入为 None）。
    if resume is not None:
        graph_input = Command(resume=resume)
    elif continue_from_checkpoint:
        graph_input = None
    else:
        graph_input = initial_state

    # 一次节点执行的生命周期：step_id（LangGraph run_id）→ 节点名。
    # 同一个节点重复执行时每次 run_id 独立，不得用节点名称作为唯一标识。
    active_steps: dict[UUID, str] = {}
    # 一次工具调用的生命周期：tool_id（Tool Runnable run_id）→ 工具名。
    # 同名工具可以并发执行，因此必须按 tool_id 配对，不能用单一 current_tool。
    active_tools: dict[UUID, str] = {}
    # 观测专用：工具/模型/节点的生命周期 Span 与 tool_call_id 映射。
    active_tool_spans: dict[UUID, tuple] = {}
    active_tool_call_ids: dict[UUID, str] = {}
    active_model_spans: dict[str, tuple] = {}
    active_step_spans: dict[UUID, object | None] = {}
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
            context.execution_token,
        )

    async def persist_tool(
        tool_id: UUID,
        tool_name: str,
        event_type: RunEventType,
        *,
        success: bool | None = None,
        error_type: str | None = None,
        error: str | None = None,
    ) -> RunEvent | None:
        return await _persist_tool_event(
            event_session_factory,
            run_id,
            attempt,
            tool_id,
            tool_name,
            event_type,
            success=success,
            error_type=error_type,
            error=error,
            execution_token=context.execution_token,
        )

    # Checkpoint 写入与 execution_token 校验绑定在同一个任务上下文：
    # 整个事件流期间，saver 每次 aput/aput_writes 都会在写事务内校验执行权。
    fence_token = None
    if (
        run_id is not None
        and context.execution_token is not None
        and thread_id is not None
    ):
        fence_token = bind_checkpoint_fence(
            run_id=run_id,
            attempt=attempt,
            execution_token=context.execution_token,
            thread_id=thread_id,
        )

    try:
        async for event in graph.astream_events(
            graph_input,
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

            # 只有后台 Run 需要模型调用统计；同步聊天没有 Run 记录，直接跳过。
            if (
                run_id is not None
                and attempt is not None
                and _is_business_model_event(event)
            ):
                identity = _model_call_identity(event)
                if identity is None:
                    continue
                call_id, model_name, node_name = identity
                kind = event["event"]
                provider = _model_provider(event)

                if kind == "on_chat_model_start":
                    active_model_spans[call_id] = (
                        _start_lifecycle_span(
                            "run.model",
                            {
                                "run_id": str(run_id),
                                "tenant_id": str(context.tenant_id),
                                "attempt": attempt,
                                "node_name": node_name,
                                "model": model_name,
                                "provider": provider,
                            },
                        ),
                        time.perf_counter(),
                    )
                    await _persist_model_started(
                        event_session_factory,
                        context.tenant_id,
                        run_id,
                        attempt,
                        call_id=call_id,
                        model_name=model_name,
                        node_name=node_name,
                        execution_token=context.execution_token,
                    )
                elif kind == "on_chat_model_end":
                    output = (event.get("data") or {}).get("output")
                    tokens = model_call_service.parse_usage(output)
                    _finish_model_span(
                        active_model_spans,
                        call_id,
                        status="succeeded",
                        provider=provider,
                        model_name=model_name,
                        tokens=tokens,
                    )
                    await _persist_model_finished(
                        event_session_factory,
                        context.tenant_id,
                        run_id,
                        attempt,
                        call_id=call_id,
                        status=ModelCallStatus.SUCCEEDED,
                        tokens=tokens,
                        error_type=None,
                        model_name=model_name,
                        node_name=node_name,
                        execution_token=context.execution_token,
                    )
                else:
                    raw_error = (event.get("data") or {}).get("error")
                    error_type = _safe_tool_error_type(raw_error)
                    _finish_model_span(
                        active_model_spans,
                        call_id,
                        status="failed",
                        provider=provider,
                        model_name=model_name,
                        error_type=error_type,
                    )
                    await _persist_model_finished(
                        event_session_factory,
                        context.tenant_id,
                        run_id,
                        attempt,
                        call_id=call_id,
                        status=ModelCallStatus.FAILED,
                        tokens=None,
                        error_type=error_type,
                        model_name=model_name,
                        node_name=node_name,
                        execution_token=context.execution_token,
                    )
                continue

            if _is_business_tool_event(event):
                tool_id = _parse_tool_id(event)
                tool_name = event["name"]
                kind = event["event"]

                if kind == "on_tool_start":
                    if tool_id in active_tools:
                        raise ToolLifecycleError(f"Tool {tool_id} 重复开始。")
                    # Tool 事件与工具事务通过单次调用的 tool_call_id 关联：
                    # ToolNode 已把 tool_call_id 注入到该调用的 config.metadata，
                    # 并发调用各持一份，不会串线。
                    tool_call_id = (event.get("metadata") or {}).get(
                        TOOL_CALL_ID_METADATA_KEY
                    )
                    if isinstance(tool_call_id, str) and tool_call_id:
                        context.register_tool_call(tool_call_id, tool_id)
                        active_tool_call_ids[tool_id] = tool_call_id
                    await persist_tool(tool_id, tool_name, RunEventType.TOOL_STARTED)
                    # 开始事件持久化成功后才登记为活动 Tool。
                    active_tools[tool_id] = tool_name
                    tool_attributes = {
                        "tool_name": tool_name,
                        "tool_id": str(tool_id),
                        "tool_call_id": active_tool_call_ids.get(tool_id),
                    }
                    if run_id is not None:
                        tool_attributes["run_id"] = str(run_id)
                        tool_attributes["tenant_id"] = str(context.tenant_id)
                    if attempt is not None:
                        tool_attributes["attempt"] = attempt
                    active_tool_spans[tool_id] = (
                        _start_lifecycle_span("run.tool", tool_attributes),
                        time.perf_counter(),
                    )
                    continue

                # 终结事件必须匹配已有活动 Tool，且名称一致；多 Tool 事件顺序
                # 不保证，只能靠 tool_id 配对，不允许终结另一个 Tool 的生命周期。
                if tool_id not in active_tools:
                    raise ToolLifecycleError(
                        f"Tool {tool_id}({tool_name}) 没有对应的开始事件，"
                        "事件流不符合预期。"
                    )
                started_name = active_tools[tool_id]
                if started_name != tool_name:
                    raise ToolLifecycleError(
                        f"Tool {tool_id} 的结束事件名称 {tool_name} "
                        f"与开始事件 {started_name} 不一致。"
                    )

                if kind == "on_tool_end":
                    success = _parse_tool_success(
                        (event.get("data") or {}).get("output"), tool_name
                    )
                    await persist_tool(
                        tool_id,
                        tool_name,
                        RunEventType.TOOL_COMPLETED,
                        success=success,
                    )
                    await _finish_tool_span(
                        active_tool_spans,
                        tool_id,
                        tool_name=tool_name,
                        status="failed" if success is False else "succeeded",
                        session_factory=event_session_factory,
                        run_id=run_id,
                        attempt=attempt,
                        tool_call_id=active_tool_call_ids.get(tool_id),
                    )
                else:
                    # on_tool_error：审批 interrupt 不是工具失败，不能写成
                    # TOOL_FAILED；其余真实异常立即记录，随后 astream_events
                    # 迭代会直接抛出原始异常；错误内容只保留安全的类型名。
                    raw_error = (event.get("data") or {}).get("error")
                    if isinstance(raw_error, GraphBubbleUp):
                        entry = active_tool_spans.pop(tool_id, None)
                        if entry is not None:
                            end_span(entry[0])
                            record_tool_call(
                                tool_name=tool_name,
                                status="interrupted",
                                duration_seconds=time.perf_counter() - entry[1],
                            )
                        active_tools.pop(tool_id)
                        active_tool_call_ids.pop(tool_id, None)
                        continue
                    error_type = _safe_tool_error_type(raw_error)
                    await persist_tool(
                        tool_id,
                        tool_name,
                        RunEventType.TOOL_FAILED,
                        error_type=error_type,
                        error=_safe_tool_error_message(error_type),
                    )
                    await _finish_tool_span(
                        active_tool_spans,
                        tool_id,
                        tool_name=tool_name,
                        status="failed",
                        session_factory=event_session_factory,
                        run_id=run_id,
                        attempt=attempt,
                        tool_call_id=active_tool_call_ids.get(tool_id),
                        error_type=error_type,
                    )
                active_tools.pop(tool_id)
                active_tool_call_ids.pop(tool_id, None)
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
                node_attributes = {"node_name": step_name}
                if run_id is not None:
                    node_attributes["run_id"] = str(run_id)
                    node_attributes["tenant_id"] = str(context.tenant_id)
                if attempt is not None:
                    node_attributes["attempt"] = attempt
                active_step_spans[step_id] = _start_lifecycle_span(
                    "run.node", node_attributes
                )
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
                node_span = active_step_spans.pop(step_id, None)
                set_span_attributes(
                    node_span,
                    node_status=str(event_type),
                    error_type=(
                        "node_error"
                        if event_type == RunEventType.STEP_FAILED
                        else None
                    ),
                )
                end_span(node_span)
    except asyncio.CancelledError:
        # 取消/超时导致的协程取消：没有实际观察到节点失败，
        # 不伪造 STEP_FAILED/STEP_COMPLETED，允许 Step 只有 started；
        # Run 本身的超时与取消状态由 Worker 原有逻辑记录。继续向上传播。
        # Tool 同理：不伪造终结事件，只清理活动记录并留下诊断日志。
        _log_incomplete_tools(run_id, active_tools)
        raise
    except GraphBubbleUp:
        # 审批 interrupt 也可能以 GraphBubbleUp 的形式冒出事件流：
        # 它不是执行失败，下面统一用 Checkpoint 状态判断是否暂停。
        pass
    except Exception:
        # 真正的节点异常：langgraph 1.2.24 不会发出 on_chain_error，
        # 在这里为所有未终结 Step 补写 STEP_FAILED（安全错误信息），
        # 然后保留并重新抛出原始异常，由 Worker 原有流程记录 Run 失败。
        # Tool 不做伪造终结事件。
        _log_incomplete_tools(run_id, active_tools)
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
    finally:
        # 取消/异常时结束尚未收尾的观测 Span，避免悬挂；不影响业务状态。
        _end_open_spans(
            active_step_spans, active_tool_spans, active_model_spans
        )
        # 正常结束、异常、取消都必须解除绑定，避免影响同一进程后续执行。
        if fence_token is not None:
            reset_checkpoint_fence(fence_token)

    # 事件流正常结束但仍有活动 Tool：只记录诊断信息，不伪造 TOOL_FAILED。
    _log_incomplete_tools(run_id, active_tools)

    # 审批暂停：interrupt 不会作为异常抛出，也不是业务失败。
    # 以 Checkpoint 状态为准判断，避免把暂停误判为执行失败。
    snapshot = None
    if thread_id is not None and getattr(graph, "checkpointer", None) is not None:
        snapshot = await graph.aget_state(config)

    if snapshot is not None and snapshot.interrupts:
        if active_steps:
            logger.info(
                "审批暂停，仍有未终结 Step（等待恢复）：run_id=%s steps=%s",
                run_id,
                ", ".join(
                    f"{name}({step_id})" for step_id, name in active_steps.items()
                ),
            )
        output = root_output or snapshot.values or {}
        output = dict(output)
        # 与 graph.ainvoke 的暂停结果保持一致，Worker 据此写入 WAITING_APPROVAL。
        output["__interrupt__"] = snapshot.interrupts
        return output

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
