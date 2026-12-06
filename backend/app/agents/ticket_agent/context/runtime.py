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

    # 高风险工具是否进入人工审批。
    approval_enabled: bool = True

    # 审批恢复执行时由 Worker 注入，用于工具事务内的 fence 校验。
    recovery_task_id: UUID | None = None
    fencing_token: int | None = None
    lease_owner: str | None = None

    # 记录详情或写入工具实际触及的工单，只有唯一 ID 时才写入 Run。
    ticket_ids: set[UUID] = field(default_factory=set, init=False, repr=False)

    # LangGraph 工具运行的 run_id 队列（按工具名 FIFO）。
    # on_tool_start 时登记，工具事务内取用，用于把 ToolExecution 的终态
    # 事件与 Tool 生命周期事件写成同一个逻辑事件。
    tool_run_ids: dict[str, list[UUID]] = field(
        default_factory=dict, init=False, repr=False
    )

    def register_tool_run(self, tool_name: str, tool_id: UUID) -> None:
        self.tool_run_ids.setdefault(tool_name, []).append(tool_id)

    def claim_tool_run(self, tool_name: str) -> UUID | None:
        pending = self.tool_run_ids.get(tool_name)
        if not pending:
            return None
        return pending.pop(0)

    # 防止多个工具并发使用同一个请求级 AsyncSession。
    db_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
    )
