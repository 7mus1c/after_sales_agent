import asyncio
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class TicketAgentContext:
    """售后工单 Agent 的可信运行时上下文。"""

    db: AsyncSession
    tenant_id: UUID
    user_id: UUID

    # Worker 设为 False，由 Worker 将工单和 Run 状态放在同一事务提交。
    commit_ticket_writes: bool = True

    # 记录详情或写入工具实际触及的工单，只有唯一 ID 时才写入 Run。
    ticket_ids: set[UUID] = field(default_factory=set, init=False, repr=False)

    # 增加一个异步锁 防止多个工具并发使用同一个 AsyncSession
    db_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
    )
