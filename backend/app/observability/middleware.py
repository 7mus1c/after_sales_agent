"""纯 ASGI 观测中间件：request_id、HTTP 指标与响应头。

刻意不使用 BaseHTTPMiddleware：SSE 长连接依赖原样透传的 ASGI 消息，
包装式中间件可能改变流式响应行为。这里只包一层 send，不触碰 receive。
"""

from __future__ import annotations

import logging
import re
import time
import uuid

from app.observability.context import bind_request_context
from app.observability.metrics import (
    http_request_finished,
    http_request_started,
    observe_http_request,
)
from app.observability.tracing import current_trace_ids, set_span_attributes

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"
TRACE_ID_HEADER = "X-Trace-ID"
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _incoming_request_id(scope) -> str | None:
    for name, value in scope.get("headers") or []:
        if name.lower() == b"x-request-id":
            try:
                candidate = value.decode("latin-1").strip()
            except Exception:  # noqa: BLE001 - 非法头忽略
                return None
            if _SAFE_REQUEST_ID.fullmatch(candidate):
                return candidate
            return None
    return None


def _route_template(scope) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str) and path:
        return path
    return "unmatched"


class ObservabilityMiddleware:
    """为每个 HTTP 请求注入 request_id、记录指标并回写 Trace 头。"""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "UNKNOWN")
        request_id = _incoming_request_id(scope) or uuid.uuid4().hex
        started_at = time.perf_counter()
        status_code = 500
        completed = False

        with bind_request_context(request_id):
            set_span_attributes(request_id=request_id)

            async def send_wrapper(message) -> None:
                nonlocal status_code, completed
                if message["type"] == "http.response.start":
                    status_code = int(message.get("status", 0) or 0)
                    completed = True
                    headers = [
                        (name, value)
                        for name, value in message.get("headers", [])
                        if name.lower()
                        not in (b"x-request-id", b"x-trace-id")
                    ]
                    headers.append(
                        (REQUEST_ID_HEADER.encode(), request_id.encode())
                    )
                    trace_id, span_id = current_trace_ids()
                    if trace_id:
                        headers.append((TRACE_ID_HEADER.encode(), trace_id.encode()))
                    set_span_attributes(
                        request_id=request_id,
                        **({"trace_id": trace_id} if trace_id else {}),
                        **({"span_id": span_id} if span_id else {}),
                    )
                    message = {**message, "headers": headers}
                await send(message)

            http_request_started(method)
            try:
                await self.app(scope, receive, send_wrapper)
            except Exception:
                status_code = 500
                raise
            finally:
                http_request_finished(method)
                duration = time.perf_counter() - started_at
                # 客户端在响应开始前断开：按 499 记录，便于与业务错误区分。
                effective_status = status_code if completed else 499
                observe_http_request(
                    method, _route_template(scope), effective_status, duration
                )
