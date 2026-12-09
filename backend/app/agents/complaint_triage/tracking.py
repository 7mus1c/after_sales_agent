"""多 Agent 研判的 Step 生命周期追踪。

只采集显式白名单中的节点：
- complaint_triage_supervisor
- policy_subagent
- logistics_subagent

不会无条件采集所有 Runnable：模型内部 Runnable、工具包装、文件系统中间件
一律忽略。事件写入使用与主图一致的 STEP_STARTED / STEP_COMPLETED /
STEP_FAILED 语义，step_id 取 LangChain 的 run_id，保证开始与终态配对。
"""

from __future__ import annotations

import asyncio
import logging
import re
from uuid import UUID

from langchain_core.callbacks import AsyncCallbackHandler

from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.models.run_event import RunEventType
from app.services import run_event_service

logger = logging.getLogger(__name__)

TRIAGE_STEP_NAMES = frozenset(
    {
        "complaint_triage_supervisor",
        "policy_subagent",
        "logistics_subagent",
    }
)

# 节点异常的安全文案：不写入原始异常文本。
SAFE_TRIAGE_STEP_ERROR = "子 Agent 执行异常，本次研判已记录该失败。"
_ERROR_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,99}$")


def _safe_error(error: BaseException | None) -> str:
    if error is None:
        return SAFE_TRIAGE_STEP_ERROR
    name = type(error).__name__
    if _ERROR_TYPE_RE.match(name):
        return f"{SAFE_TRIAGE_STEP_ERROR}（{name}）"
    return SAFE_TRIAGE_STEP_ERROR


class TriageStepRecorder(AsyncCallbackHandler):
    """把白名单节点的链生命周期写入 RunEvent。

    同步聊天（run_id 为空）没有 Run 事件，直接跳过；
    事件写入失败只记录日志，不中断研判本身。
    """

    def __init__(self, context: TicketAgentContext) -> None:
        self._context = context
        self._active: dict[UUID, str] = {}
        self._lock = asyncio.Lock()

    async def _persist(
        self, step_id: UUID, step_name: str, event_type: RunEventType, error: str | None = None
    ) -> None:
        context = self._context
        if (
            context.run_id is None
            or context.attempt is None
            or context.session_factory is None
        ):
            return
        try:
            async with context.session_factory.begin() as db:
                await run_event_service.record_step_event(
                    db,
                    context.run_id,
                    event_type=event_type,
                    attempt=context.attempt,
                    step_id=step_id,
                    step_name=step_name,
                    error=error,
                    execution_token=context.execution_token,
                )
        except Exception:  # noqa: BLE001 - 追踪失败不得中断研判
            logger.exception(
                "写入多 Agent Step 事件失败：run_id=%s step_id=%s",
                context.run_id,
                step_id,
            )

    async def on_chain_start(
        self,
        serialized,
        inputs,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        name: str | None = None,
        metadata=None,
        **kwargs,
    ) -> None:
        if name not in TRIAGE_STEP_NAMES:
            return
        async with self._lock:
            if run_id in self._active:
                # 同一 run 重复开始：不重复写事件，保持配对语义。
                return
            self._active[run_id] = name
        await self._persist(run_id, name, RunEventType.STEP_STARTED)

    async def on_chain_end(
        self,
        outputs,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        name: str | None = None,
        **kwargs,
    ) -> None:
        async with self._lock:
            step_name = self._active.pop(run_id, None)
        if step_name is None:
            return
        await self._persist(run_id, step_name, RunEventType.STEP_COMPLETED)

    async def on_chain_error(
        self,
        error: BaseException,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        name: str | None = None,
        **kwargs,
    ) -> None:
        async with self._lock:
            step_name = self._active.pop(run_id, None)
        if step_name is None:
            return
        await self._persist(
            run_id, step_name, RunEventType.STEP_FAILED, _safe_error(error)
        )
