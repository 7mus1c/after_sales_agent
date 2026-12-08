"""评测期间禁用真实业务写入。

评测调用的是生产答案生成链路，而生产图里挂着创建工单、发起退款 / 换货、
提交投诉等写操作工具。评测只关心「知识库问答答得对不对」，绝不能因为模型
自主决定调用写工具而在业务库里留下真实单据。

这里做的是**进程内**保护：只在评测进程里把写服务替换成抛错版本，生产代码、
生产工具实现、数据库都不改；退出上下文后原函数自动还原（中途抛异常也还原）。

两条硬性约束：

1. **fail-closed**：``BLOCKED_WRITES`` 里登记的模块或函数找不到时直接报错并
   终止评测，绝不静默跳过——跳过等于把某个写入口留在开启状态。
2. **必须独立进程**：保护是 monkeypatch 进程内的模块属性，因此评测要用独立
   CLI 进程运行（``python -m evaluation.rag.runner``），不要在同进程里与
   业务请求并发执行；业务进程不受本保护影响。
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


class WriteProtectionConfigError(RuntimeError):
    """写保护配置与实际代码不一致（模块或函数不存在）。

    这种情况必须终止评测：无法确认该写入口已经被禁用。
    """


@contextmanager
def block_business_writes() -> Iterator[list[str]]:
    """临时禁用业务写操作，产出被拦截记录的列表。

    用法::

        with block_business_writes() as blocked:
            ...跑 Agent...
        report["blocked_writes"] = blocked

    只要有任何登记的写函数不存在，就抛 :class:`WriteProtectionConfigError`，
    并在抛出前把已替换的函数还原，避免半启用状态。
    """

    blocked: list[str] = []
    originals: list[tuple[object, str, object]] = []

    def _make_blocker(qualified_name: str):
        async def _blocked(*args, **kwargs):
            blocked.append(qualified_name)
            raise BusinessWriteBlockedError(f"评测模式禁止业务写入：{qualified_name}")

        return _blocked

    try:
        for module_path, names in BLOCKED_WRITES.items():
            try:
                module = importlib.import_module(module_path)
            except ImportError as error:  # 模块被改名/删除：fail-closed
                raise WriteProtectionConfigError(
                    f"写保护配置失效：无法导入 {module_path}（{error}）"
                ) from error
            for name in names:
                original = getattr(module, name, None)
                if original is None or not callable(original):
                    raise WriteProtectionConfigError(
                        f"写保护配置失效：{module_path}.{name} 不存在或不可调用"
                    )
                originals.append((module, name, original))
                setattr(module, name, _make_blocker(f"{module_path}.{name}"))
        yield blocked
    finally:
        # 无论成败都还原，避免影响同进程里的其它逻辑。
        for module, name, original in originals:
            setattr(module, name, original)


__all__ = [
    "BLOCKED_WRITES",
    "BusinessWriteBlockedError",
    "WriteProtectionConfigError",
    "block_business_writes",
]
