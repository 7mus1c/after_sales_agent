import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class TicketAgentContext:
    """售后工单 Agent 的可信运行时上下文。

    后台 Run 执行时不会持有长生命周期 Session：读取类工具和副作用工具
    都通过 session_factory 创建独立短事务，避免审批等待期间占着连接。
    """

    tenant_id: UUID
    user_id: UUID

    # 普通同步聊天使用的请求级 Session；后台 Run 模式下为 None。
    db: AsyncSession | None = None

    # 后台 Run 执行时才有值：普通同步聊天不进入审批与幂等流程。
    run_id: UUID | None = None
    attempt: int | None = None

    # 工具使用独立短事务，每次从这里创建新的 Session。
    session_factory: Callable[[], AsyncSession] | None = None

    # 本次执行的 Run 执行权令牌快照。工具事务、审批创建与事件写入都会
    # 用它在数据库边界校验；Run 被接管后旧 Worker 的写入会被拒绝。
    execution_token: int | None = None

    # 高风险工具是否进入人工审批。
    approval_enabled: bool = True

    # 审批恢复执行时由 Worker 注入，用于工具事务内的 fence 校验。
    recovery_task_id: UUID | None = None
    fencing_token: int | None = None
    lease_owner: str | None = None

    # 记录详情或写入工具实际触及的工单，只有唯一 ID 时才写入 Run。
    ticket_ids: set[UUID] = field(default_factory=set, init=False, repr=False)

    # 本次运行中知识库检索命中的引用：citation_id → 结构化引用。
    # 由 Knowledge Tool 在校验真实 Chunk 后写入；同步聊天直接从 Context 返回，
    # 后台 Run 同时在检索发生时持久化到 AgentRun.citations。
    knowledge_citations: dict[str, dict] = field(
        default_factory=dict, init=False, repr=False
    )

    # 单次 Tool 调用身份映射：tool_call_id → LangGraph tool run_id。
    # 由事件流在 on_tool_start 时按 metadata.tool_call_id 精确登记，
    # 工具事务内按自己的 tool_call_id 取用，不依赖工具名或调用顺序。
    # 该状态挂在每次 Run 独立的 Context 上，不跨 Run / attempt 共享。
    tool_run_ids: dict[str, UUID] = field(
        default_factory=dict, init=False, repr=False
    )
    # 事件流是否正在消费本 Run：只有此时才需要等待 on_tool_start 登记。
    event_stream_active: bool = field(default=False, init=False, repr=False)
    _tool_call_ready: dict[str, asyncio.Event] = field(
        default_factory=dict, init=False, repr=False
    )

    def register_tool_call(self, tool_call_id: str, tool_id: UUID) -> None:
        self.tool_run_ids[tool_call_id] = tool_id
        ready = self._tool_call_ready.get(tool_call_id)
        if ready is not None:
            ready.set()

    def claim_tool_call(self, tool_call_id: str | None) -> UUID | None:
        if not tool_call_id:
            return None
        return self.tool_run_ids.get(tool_call_id)

    async def wait_tool_call(
        self, tool_call_id: str | None, timeout: float
    ) -> UUID | None:
        """等待事件流按 tool_call_id 登记本次调用的 tool_id。

        并发调用各自等待自己的 tool_call_id，不会因为执行顺序不同而错配；
        超时返回 None，工具事务退化为不写终态事件（事件流仍会补偿写入）。
        """

        if not tool_call_id:
            return None
        tool_id = self.tool_run_ids.get(tool_call_id)
        if tool_id is not None:
            return tool_id
        ready = self._tool_call_ready.setdefault(tool_call_id, asyncio.Event())
        try:
            await asyncio.wait_for(ready.wait(), timeout)
        except TimeoutError:
            return None
        finally:
            self._tool_call_ready.pop(tool_call_id, None)
        return self.tool_run_ids.get(tool_call_id)

    # 防止多个工具并发使用同一个请求级 AsyncSession。
    db_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
    )
