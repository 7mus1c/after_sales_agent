"""项目级可观测性：Trace、Metrics 与结构化日志的统一入口。

设计边界：
- 观测失败绝不影响业务：初始化、导出、抓取全部做了异常隔离。
- ContextVar 只用于同进程传播；跨进程依赖 W3C traceparent 持久化。
- 不把 run_id / tenant_id 等高基数字段写入 Prometheus Label。
"""

from app.observability.context import (
    bind_request_context,
    bind_run_context,
    current_request_id,
    current_run_context,
)
from app.observability.logging_setup import (
    configure_structured_logging,
    redact_text,
    redact_value,
)
from app.observability.metrics import (
    render_metrics,
    register_pool_metrics,
    set_dependency_up,
)
from app.observability.setup import (
    setup_api_observability,
    setup_worker_observability,
    shutdown_observability,
)
from app.observability.tracing import (
    capture_trace_context,
    context_from_trace_context,
    current_trace_ids,
    get_tracer,
    run_span,
    set_span_attributes,
    span,
)

__all__ = [
    "bind_request_context",
    "bind_run_context",
    "capture_trace_context",
    "configure_structured_logging",
    "context_from_trace_context",
    "current_request_id",
    "current_run_context",
    "current_trace_ids",
    "get_tracer",
    "redact_text",
    "redact_value",
    "register_pool_metrics",
    "render_metrics",
    "run_span",
    "set_dependency_up",
    "set_span_attributes",
    "setup_api_observability",
    "setup_worker_observability",
    "shutdown_observability",
    "span",
]
