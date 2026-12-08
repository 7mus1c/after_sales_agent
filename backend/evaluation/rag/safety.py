"""评测期间禁用真实业务写入。

评测调用的是生产答案生成链路，而生产图里挂着创建工单、发起退款 / 换货、
提交投诉等写操作工具。评测只关心「知识库问答答得对不对」，绝不能因为模型
自主决定调用写工具而在业务库里留下真实单据。

这里做的是**进程内**保护：只在评测进程里把写服务替换成抛错版本，生产代码、
生产工具实现、数据库都不改；退出上下文后原函数自动还原。
"""

from __future__ import annotations

import importlib
from contextlib import contextmanager
from typing import Iterator

# 模块路径 → 需要禁用的写函数名（只读函数保持可用）。
BLOCKED_WRITES: dict[str, tuple[str, ...]] = {
    "app.services.ticket_service": (
        "create_ticket",
        "update_ticket",
        "change_ticket_status",
    ),
    "app.services.refund_service": (
        "create_refund",
        "mark_processing",
        "process_refund",
        "cancel",
    ),
    "app.services.exchange_service": (
        "create_exchange",
        "process_exchange",
        "cancel",
    ),
    "app.services.complaint_service": (
        "create_complaint",
        "escalate_complaint",
    ),
}


class BusinessWriteBlockedError(RuntimeError):
    """评测模式下试图写业务数据；工具会收到明确错误而不是静默成功。"""


@contextmanager
def block_business_writes() -> Iterator[list[str]]:
    """临时禁用业务写操作，产出被拦截记录的列表。

    用法::

        with block_business_writes() as blocked:
            ...跑 Agent...
        report["blocked_writes"] = blocked
    """

    blocked: list[str] = []
    originals: list[tuple[object, str, object]] = []

    def _make_blocker(qualified_name: str):
        async def _blocked(*args, **kwargs):
            blocked.append(qualified_name)
            raise BusinessWriteBlockedError(
                f"评测模式禁止业务写入：{qualified_name}"
            )

        return _blocked

    try:
        for module_path, names in BLOCKED_WRITES.items():
            module = importlib.import_module(module_path)
            for name in names:
                if not hasattr(module, name):
                    continue
                originals.append((module, name, getattr(module, name)))
                setattr(module, name, _make_blocker(f"{module_path}.{name}"))
        yield blocked
    finally:
        # 无论成败都还原，避免影响同进程里的其它逻辑。
        for module, name, original in originals:
            setattr(module, name, original)


__all__ = [
    "BLOCKED_WRITES",
    "BusinessWriteBlockedError",
    "block_business_writes",
]
