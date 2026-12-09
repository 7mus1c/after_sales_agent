"""评估期间的业务写隔离策略（按执行上下文生效，不做进程级替换）。

评估需要两条约束：只允许对本次校验通过的合成订单创建退款/换货草稿，且
禁止真实出款。早期实现用 ``setattr`` 替换业务模块里的函数，这会影响同一
进程内的并发业务请求（业务请求会「继承」评估订单限制），退出时还原也依赖
正确的上下文边界。

这里改用 ``contextvars``：

- 策略只在当前执行上下文、以及由它派生出的 asyncio 任务里可见；
- 普通业务请求各自拥有独立上下文，读不到评估策略，行为完全不变；
- 上下文退出（含异常退出）时自动还原，不会残留安全状态。

业务服务在写操作入口调用 :func:`ensure_draft_write_allowed` /
:func:`ensure_payout_allowed`，没有评估策略时是零开销的 no-op。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Iterator
from uuid import UUID


class EvaluationWriteBlocked(RuntimeError):
    """评估上下文拒绝了对非合成订单或出款类业务写操作。"""


@dataclass
class EvaluationWriteStats:
    """一次评估执行内的被拦截写操作统计（供报告读取）。"""

    blocked_drafts: int = 0
    blocked_payouts: int = 0
    blocked_operations: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.blocked_drafts + self.blocked_payouts


@dataclass(frozen=True)
class EvaluationWritePolicy:
    """评估写策略：草稿只允许写 ``allowed_order_id``，出款一律禁止。"""

    allowed_order_id: str | None
    block_payout: bool
    stats: EvaluationWriteStats


_policy: ContextVar[EvaluationWritePolicy | None] = ContextVar(
    "after_sales_evaluation_write_policy", default=None
)


def current_evaluation_policy() -> EvaluationWritePolicy | None:
    """返回当前执行上下文里的评估写策略；普通业务请求为 None。"""

    return _policy.get()


@contextmanager
def evaluation_write_policy(
    *,
    allowed_order_id: UUID | str | None,
    block_payout: bool = True,
    stats: EvaluationWriteStats | None = None,
) -> Iterator[EvaluationWriteStats]:
    """在评估执行期间启用写隔离策略，退出时（含异常）自动还原。"""

    active = stats if stats is not None else EvaluationWriteStats()
    policy = EvaluationWritePolicy(
        allowed_order_id=(
            None if allowed_order_id is None else str(allowed_order_id)
        ),
        block_payout=block_payout,
        stats=active,
    )
    token: Token = _policy.set(policy)
    try:
        yield active
    finally:
        _policy.reset(token)


def ensure_draft_write_allowed(order_id: UUID | str | None) -> None:
    """评估上下文内只允许对本次校验的合成订单创建退款/换货草稿。"""

    policy = _policy.get()
    if policy is None:
        return
    if (
        policy.allowed_order_id is None
        or order_id is None
        or str(order_id) != policy.allowed_order_id
    ):
        policy.stats.blocked_drafts += 1
        policy.stats.blocked_operations.append(f"draft:{order_id}")
        raise EvaluationWriteBlocked(
            f"评估上下文禁止为非合成订单写入业务草稿：{order_id}"
        )


def ensure_payout_allowed(operation: str) -> None:
    """评估上下文内禁止真实出款与业务状态升级。"""

    policy = _policy.get()
    if policy is None or not policy.block_payout:
        return
    policy.stats.blocked_payouts += 1
    policy.stats.blocked_operations.append(f"payout:{operation}")
    raise EvaluationWriteBlocked(f"评估上下文禁止业务出款：{operation}")


__all__ = [
    "EvaluationWriteBlocked",
    "EvaluationWritePolicy",
    "EvaluationWriteStats",
    "current_evaluation_policy",
    "ensure_draft_write_allowed",
    "ensure_payout_allowed",
    "evaluation_write_policy",
]
