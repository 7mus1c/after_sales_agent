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

    # 增加一个异步锁 防止多个工具并发使用同一个 AsyncSession
    db_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
    )
