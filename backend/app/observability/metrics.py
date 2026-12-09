"""Prometheus 指标定义与采集辅助。

约束：
- 只允许低基数 Label：method / route 模板 / status / 工具名 / 模型名 / 依赖名。
- run_id、tenant_id、order_id 等高基数字段只进入 Trace 属性或日志，不做 Label。
- 指标采集本身不执行任何业务写操作，异常一律吞掉，不阻断请求。
"""

from __future__ import annotations

import logging
from typing import Any

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from prometheus_client.metrics_core import GaugeMetricFamily

logger = logging.getLogger(__name__)

REGISTRY = CollectorRegistry(auto_describe=True)

try:  # 进程与运行时指标：便于 Grafana 观察内存与 CPU。
    from prometheus_client import ProcessCollector, PlatformCollector

    ProcessCollector(registry=REGISTRY)
    PlatformCollector(registry=REGISTRY)
except Exception:  # noqa: BLE001 - 平台指标不可用时不影响业务指标
    logger.debug("注册进程级 Prometheus 指标失败", exc_info=True)

_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
_RUN_DURATION_BUCKETS = (0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0)
_MODEL_DURATION_BUCKETS = (0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 30.0, 60.0)
_TOOL_DURATION_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)

# ------------------------------ API ------------------------------
HTTP_REQUESTS = Counter(
    "after_sales_http_requests_total",
    "HTTP 请求总数",
    ["method", "route", "status"],
    registry=REGISTRY,
)
HTTP_ERRORS = Counter(
    "after_sales_http_request_errors_total",
    "HTTP 5xx 错误请求总数",
    ["method", "route", "status_class"],
    registry=REGISTRY,
)
HTTP_DURATION = Histogram(
    "after_sales_http_request_duration_seconds",
    "HTTP 请求耗时（秒）",
    ["method", "route"],
    buckets=_DURATION_BUCKETS,
    registry=REGISTRY,
)
HTTP_IN_PROGRESS = Gauge(
    "after_sales_http_requests_in_progress",
    "当前正在处理的 HTTP 请求数",
    ["method"],
    registry=REGISTRY,
)
APP_READY = Gauge(
    "after_sales_app_ready",
    "Readiness 状态：1 表示关键依赖可用",
    registry=REGISTRY,
)

# ----------------------------- Worker -----------------------------
WORKER_ALIVE = Gauge(
    "after_sales_worker_alive",
    "Worker 主循环存活状态：1 表示心跳正常",
    registry=REGISTRY,
)
WORKER_LAST_HEARTBEAT = Gauge(
    "after_sales_worker_last_heartbeat_timestamp_seconds",
    "Worker 最近一次心跳的 Unix 时间戳",
    registry=REGISTRY,
)
WORKER_IN_PROGRESS = Gauge(
    "after_sales_worker_in_progress_runs",
    "当前正在执行的 Run 数量",
    registry=REGISTRY,
)
WORKER_RUNS_CLAIMED = Counter(
    "after_sales_worker_runs_claimed_total",
    "Worker 领取的 Run 总数",
    registry=REGISTRY,
)
WORKER_RUNS_COMPLETED = Counter(
    "after_sales_worker_runs_completed_total",
    "Worker 执行成功的 Run 总数",
    registry=REGISTRY,
)
WORKER_RUNS_FAILED = Counter(
    "after_sales_worker_runs_failed_total",
    "Worker 执行失败的 Run 总数",
    registry=REGISTRY,
)
WORKER_RUNS_RECOVERED = Counter(
    "after_sales_worker_runs_recovered_total",
    "通过崩溃恢复继续执行的 Run 数量",
    registry=REGISTRY,
)
WORKER_RUN_DURATION = Histogram(
    "after_sales_worker_run_duration_seconds",
    "单次 Run 执行耗时（秒）",
    buckets=_RUN_DURATION_BUCKETS,
    registry=REGISTRY,
)
WORKER_LEASE_EXPIRED = Counter(
    "after_sales_worker_lease_expired_total",
    "租约过期被接管的 Run 数量",
    registry=REGISTRY,
)
WORKER_RECOVERY_TASKS = Counter(
    "after_sales_worker_recovery_tasks_total",
    "恢复任务处理数量",
    ["kind", "outcome"],
    registry=REGISTRY,
)

# ------------------------------ Agent ------------------------------
AGENT_MODEL_CALLS = Counter(
    "after_sales_agent_model_calls_total",
    "模型调用总数",
    ["provider", "model", "status"],
    registry=REGISTRY,
)
AGENT_MODEL_DURATION = Histogram(
    "after_sales_agent_model_call_duration_seconds",
    "模型调用耗时（秒）",
    ["provider", "model"],
    buckets=_MODEL_DURATION_BUCKETS,
    registry=REGISTRY,
)
AGENT_MODEL_TOKENS = Counter(
    "after_sales_agent_model_tokens_total",
    "模型 Token 使用量",
    ["provider", "model", "kind"],
    registry=REGISTRY,
)
AGENT_TOOL_CALLS = Counter(
    "after_sales_agent_tool_calls_total",
    "工具调用总数",
    ["tool_name", "status"],
    registry=REGISTRY,
)
AGENT_TOOL_DURATION = Histogram(
    "after_sales_agent_tool_call_duration_seconds",
    "工具调用耗时（秒）",
    ["tool_name"],
    buckets=_TOOL_DURATION_BUCKETS,
    registry=REGISTRY,
)
AGENT_APPROVALS_WAITING = Gauge(
    "after_sales_agent_approvals_waiting",
    "当前等待人工审批的数量",
    registry=REGISTRY,
)

# ----------------------------- 依赖 ------------------------------
DEPENDENCY_UP = Gauge(
    "after_sales_dependency_up",
    "依赖可用状态：1 可用，0 不可用",
    ["dependency"],
    registry=REGISTRY,
)


def observe_http_request(
    method: str, route: str, status_code: int, duration_seconds: float
) -> None:
    """记录一次 HTTP 请求的计数与耗时（route 必须是路由模板）。"""

    try:
        method = (method or "UNKNOWN").upper()
        route = route or "unmatched"
        status_text = str(status_code)
        HTTP_REQUESTS.labels(method=method, route=route, status=status_text).inc()
        HTTP_DURATION.labels(method=method, route=route).observe(
            max(duration_seconds, 0.0)
        )
        if status_code >= 500:
            HTTP_ERRORS.labels(
                method=method, route=route, status_class="5xx"
            ).inc()
    except Exception:  # noqa: BLE001 - 指标失败不得影响请求
        logger.debug("记录 HTTP 指标失败", exc_info=True)


def http_request_started(method: str) -> None:
    try:
        HTTP_IN_PROGRESS.labels(method=(method or "UNKNOWN").upper()).inc()
    except Exception:  # noqa: BLE001
        pass


def http_request_finished(method: str) -> None:
    try:
        HTTP_IN_PROGRESS.labels(method=(method or "UNKNOWN").upper()).dec()
    except Exception:  # noqa: BLE001
        pass


def set_dependency_up(dependency: str, available: bool) -> None:
    try:
        DEPENDENCY_UP.labels(dependency=dependency).set(1 if available else 0)
    except Exception:  # noqa: BLE001
        pass


def mark_worker_heartbeat(alive: bool = True) -> None:
    """更新 Worker 存活与心跳时间；主循环每轮调用一次。"""

    import time

    try:
        WORKER_ALIVE.set(1 if alive else 0)
        if alive:
            WORKER_LAST_HEARTBEAT.set(time.time())
    except Exception:  # noqa: BLE001
        pass


def record_worker_run_duration(duration_seconds: float) -> None:
    try:
        WORKER_RUN_DURATION.observe(max(duration_seconds, 0.0))
    except Exception:  # noqa: BLE001
        pass


def record_model_call(
    *,
    provider: str,
    model: str,
    status: str,
    duration_seconds: float | None = None,
    tokens: tuple[int, int, int] | None = None,
) -> None:
    """记录一次模型调用；tokens 为 (prompt, completion, total)。"""

    provider = (provider or "unknown")[:60]
    model = (model or "unknown")[:80]
    try:
        AGENT_MODEL_CALLS.labels(
            provider=provider, model=model, status=status
        ).inc()
        if duration_seconds is not None:
            AGENT_MODEL_DURATION.labels(provider=provider, model=model).observe(
                max(duration_seconds, 0.0)
            )
        if tokens is not None:
            prompt_tokens, completion_tokens, total_tokens = tokens
            for kind, value in (
                ("prompt", prompt_tokens),
                ("completion", completion_tokens),
                ("total", total_tokens),
            ):
                if value:
                    AGENT_MODEL_TOKENS.labels(
                        provider=provider, model=model, kind=kind
                    ).inc(value)
    except Exception:  # noqa: BLE001 - 指标失败不得影响模型调用
        logger.debug("记录模型指标失败", exc_info=True)


def record_tool_call(
    *,
    tool_name: str,
    status: str,
    duration_seconds: float | None = None,
) -> None:
    tool_name = (tool_name or "unknown")[:100]
    try:
        AGENT_TOOL_CALLS.labels(tool_name=tool_name, status=status).inc()
        if duration_seconds is not None:
            AGENT_TOOL_DURATION.labels(tool_name=tool_name).observe(
                max(duration_seconds, 0.0)
            )
    except Exception:  # noqa: BLE001 - 指标失败不得影响工具调用
        logger.debug("记录工具指标失败", exc_info=True)


class _DatabasePoolCollector:
    """在 Prometheus 抓取时读取 SQLAlchemy 连接池状态，避免后台轮询。"""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def collect(self):
        pool = getattr(self._engine, "pool", None)
        if pool is None:
            return
        gauge = GaugeMetricFamily(
            "after_sales_db_pool_connections",
            "SQLAlchemy 连接池连接数",
            labels=["state"],
        )
        try:
            size = float(pool.size())
            checked_out = float(pool.checkedout())
            gauge.add_metric(["size"], size)
            gauge.add_metric(["checked_out"], checked_out)
            gauge.add_metric(["idle"], max(size - checked_out, 0.0))
            gauge.add_metric(["overflow"], float(max(pool.overflow(), 0)))
        except Exception:  # noqa: BLE001 - 连接池不可观测时返回空集合
            return
        yield gauge


_POOL_REGISTERED: set[int] = set()


def register_pool_metrics(engine: Any) -> None:
    """为指定 Engine 注册连接池抓取器；重复注册会被忽略。"""

    if engine is None:
        return
    key = id(engine)
    if key in _POOL_REGISTERED:
        return
    try:
        REGISTRY.register(_DatabasePoolCollector(engine))
        _POOL_REGISTERED.add(key)
    except Exception:  # noqa: BLE001 - 指标注册失败不得阻断启动
        logger.debug("注册连接池指标失败", exc_info=True)


def render_metrics() -> tuple[bytes, str]:
    """返回 Prometheus 文本与 Content-Type；失败时返回空指标。"""

    try:
        return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
    except Exception:  # noqa: BLE001 - 抓取失败不得影响业务
        logger.debug("生成 Prometheus 指标失败", exc_info=True)
        return b"", CONTENT_TYPE_LATEST
