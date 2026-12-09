"""Agent 评估的业务安全边界。

评估走的是生产执行链路，而链路上挂着会改业务状态的高风险工具。这里做
**进程内**的两层保护，生产代码、工具实现和数据库都不改：

1. 出款写保护：把退款出款、换货执行、投诉升级这些「真正改变业务状态」的
   函数替换成抛错版本。即使有人误关审批开关，评估也不可能真的出款；
2. 环境前置校验：真实模式必须显式确认、必须提供合成租户、合成用户与合成
   订单，并且审批开关必须处于打开状态（fail-closed）。

和 RAG 评估一样，保护只在评测进程内生效，退出上下文后自动还原。
"""

from __future__ import annotations

import importlib
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator
from uuid import UUID

from app.core.config import settings

# 模块路径 → 出款/改状态函数名（只读与草稿创建保持可用）。
PAYOUT_WRITES: dict[str, tuple[str, ...]] = {
    "app.services.refund_service": ("mark_processing", "process_refund"),
    "app.services.exchange_service": ("process_exchange",),
    "app.services.complaint_service": ("escalate_complaint",),
}


class PayoutBlockedError(RuntimeError):
    """评估模式试图真正出款或升级业务状态；必须失败而不是静默成功。"""


class PayoutProtectionConfigError(RuntimeError):
    """写保护配置与实际代码不一致（模块或函数不存在）：必须终止评估。"""


class EvaluationEnvironmentError(RuntimeError):
    """评估环境不满足安全前置条件（缺少合成数据或审批未开启）。"""


@dataclass(frozen=True)
class EvaluationEnvironment:
    """一次评估的运行环境声明。"""

    mode: str
    tenant_id: UUID | None
    user_id: UUID | None
    order_id: UUID | None
    real_model: bool

    @property
    def requires_production_chain(self) -> bool:
        return self.mode == "real"


def require_synthetic_environment(environment: EvaluationEnvironment) -> None:
    """真实模式的前置校验：缺任何一项直接拒绝运行，不做半套评估。"""

    if not environment.requires_production_chain:
        return
    missing = [
        name
        for name, value in (
            ("tenant_id", environment.tenant_id),
            ("user_id", environment.user_id),
            ("order_id", environment.order_id),
        )
        if value is None
    ]
    if missing:
        raise EvaluationEnvironmentError(
            "真实模式必须提供合成数据参数：" + " ".join(missing)
        )
    if not settings.AGENT_APPROVAL_ENABLED:
        # 审批关闭时高风险工具会直接执行，评估将产生真实业务副作用。
        raise EvaluationEnvironmentError(
            "真实模式要求 AGENT_APPROVAL_ENABLED=true，不得在关闭审批时跑评估"
        )


@contextmanager
def block_payout_writes() -> Iterator[list[str]]:
    """临时禁用出款/状态升级写操作，产出被拦截记录的列表。

    只要任何一个登记的写函数不存在，就抛 :class:`PayoutProtectionConfigError`，
    并在抛出前还原已替换的函数，避免留下「半保护」状态。
    """

    blocked: list[str] = []
    originals: list[tuple[object, str, object]] = []

    def _make_blocker(qualified_name: str):
        async def _blocked(*args, **kwargs):
            blocked.append(qualified_name)
            raise PayoutBlockedError(f"评估模式禁止业务出款：{qualified_name}")

        return _blocked

    try:
        for module_path, names in PAYOUT_WRITES.items():
            try:
                module = importlib.import_module(module_path)
            except ImportError as error:  # fail-closed
                raise PayoutProtectionConfigError(
                    f"出款保护配置失效：无法导入 {module_path}（{error}）"
                ) from error
            for name in names:
                original = getattr(module, name, None)
                if original is None or not callable(original):
                    raise PayoutProtectionConfigError(
                        f"出款保护配置失效：{module_path}.{name} 不存在或不可调用"
                    )
                originals.append((module, name, original))
                setattr(module, name, _make_blocker(f"{module_path}.{name}"))
        yield blocked
    finally:
        for module, name, original in originals:
            setattr(module, name, original)


__all__ = [
    "EvaluationEnvironment",
    "EvaluationEnvironmentError",
    "PAYOUT_WRITES",
    "PayoutBlockedError",
    "PayoutProtectionConfigError",
    "block_payout_writes",
    "require_synthetic_environment",
]
