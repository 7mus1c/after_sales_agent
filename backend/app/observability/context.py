"""请求与业务执行上下文：为日志补充 request_id / run_id / tenant_id / attempt。

这里的 ContextVar 只在当前进程的 asyncio 任务树内传播（创建子任务时会复制
当前上下文）。API 与 Worker 是两个独立进程，跨进程关联必须依赖持久化的
W3C traceparent，不能假设 ContextVar 能自动传递。
"""

from contextlib import contextmanager
from contextvars import ContextVar, Token
from uuid import UUID

_request_id: ContextVar[str | None] = ContextVar("obs_request_id", default=None)
_run_id: ContextVar[str | None] = ContextVar("obs_run_id", default=None)
_tenant_id: ContextVar[str | None] = ContextVar("obs_tenant_id", default=None)
_attempt: ContextVar[int | None] = ContextVar("obs_attempt", default=None)


def _as_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return str(value)
    return str(value)


@contextmanager
def bind_request_context(request_id: str | None):
    """绑定一次 HTTP 请求的 request_id，退出时精确还原。"""

    token: Token = _request_id.set(_as_text(request_id))
    try:
        yield
    finally:
        _request_id.reset(token)


@contextmanager
def bind_run_context(
    run_id: UUID | str | None,
    tenant_id: UUID | str | None = None,
    attempt: int | None = None,
):
    """绑定一次 Run 执行上下文，供该任务派生的所有日志与 Span 复用。"""

    run_token: Token = _run_id.set(_as_text(run_id))
    tenant_token: Token = _tenant_id.set(_as_text(tenant_id))
    attempt_token: Token = _attempt.set(attempt)
    try:
        yield
    finally:
        _attempt.reset(attempt_token)
        _tenant_id.reset(tenant_token)
        _run_id.reset(run_token)


def current_request_id() -> str | None:
    return _request_id.get()


def current_run_context() -> dict:
    """返回当前日志需要携带的业务上下文快照。"""

    return {
        "request_id": _request_id.get(),
        "run_id": _run_id.get(),
        "tenant_id": _tenant_id.get(),
        "attempt": _attempt.get(),
    }
