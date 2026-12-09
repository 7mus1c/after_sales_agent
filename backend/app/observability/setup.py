"""可观测性初始化入口（API 与 Worker 共用）。

所有步骤都做了异常隔离：观测组件缺失、端口占用、Collector 不可达
都不会阻断 API 或 Worker 的核心业务。
"""

from __future__ import annotations

import logging

from app.core.config import settings
from app.observability.health import WorkerHealth, start_metrics_server
from app.observability.logging_setup import (
    configure_structured_logging,
    flush_and_shutdown_log_export,
)
from app.observability.metrics import register_pool_metrics
from app.observability.middleware import ObservabilityMiddleware
from app.observability.tracing import setup_tracing

logger = logging.getLogger(__name__)

# FastAPI 自动埋点排除项：健康检查与指标抓取不产生 Trace 噪声。
_EXCLUDED_URLS = "/health,/health/live,/health/ready,/metrics"


def _instrument_libraries(provider, engine=None) -> None:
    """开启 SQLAlchemy 与 HTTP Client 自动埋点；禁用 SQL 注释注入。"""

    if provider is None:
        return
    try:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

        # 显式传入 sync_engine：异步 Engine 的语句事件挂在同步内核上，
        # 只传全局开关时会缺少具体 SQL Span。
        sync_engine = getattr(engine, "sync_engine", engine)
        # enable_commenter 会改写真实 SQL 文本，这里显式保持关闭。
        SQLAlchemyInstrumentor().instrument(
            engine=sync_engine, tracer_provider=provider
        )
        HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    except Exception:  # noqa: BLE001 - 自动埋点失败只丢失数据库调用明细
        logger.exception("SQLAlchemy / HTTPX 自动埋点初始化失败。")


def setup_api_observability(app, engine=None) -> None:
    """配置 API 的结构化日志、Trace、指标与请求中间件。"""

    if getattr(app.state, "observability_configured", False):
        return
    app.state.observability_configured = True

    service_name = f"{settings.OBSERVABILITY_SERVICE_NAME}-api"
    try:
        configure_structured_logging(service_name)
    except Exception:  # noqa: BLE001 - 日志配置失败不得阻断启动
        logger.exception("结构化日志初始化失败，继续使用默认日志。")

    provider = setup_tracing(service_name)
    register_pool_metrics(engine)

    # 先加业务中间件，再加 ASGI 埋点：OTEL 中间件位于最外层，
    # 这样 request_id / 路由模板能读取到当前 Span。
    app.add_middleware(ObservabilityMiddleware)

    if provider is None:
        return

    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(
            app,
            tracer_provider=provider,
            excluded_urls=_EXCLUDED_URLS,
            exclude_spans=["receive", "send"],
        )
    except Exception:  # noqa: BLE001 - 自动埋点失败不影响手工 Span
        logger.exception("FastAPI 自动埋点初始化失败。")

    _instrument_libraries(provider, engine)


def setup_worker_observability(engine=None) -> tuple[WorkerHealth, object]:
    """配置 Worker 的日志、Trace、指标服务与心跳，返回健康状态与 HTTP 服务。"""

    service_name = f"{settings.OBSERVABILITY_SERVICE_NAME}-worker"
    try:
        configure_structured_logging(service_name)
    except Exception:  # noqa: BLE001
        logger.exception("Worker 结构化日志初始化失败，继续使用默认日志。")

    provider = setup_tracing(service_name)
    register_pool_metrics(engine)
    _instrument_libraries(provider, engine)

    health = WorkerHealth()
    server = start_metrics_server(
        settings.OBSERVABILITY_WORKER_METRICS_HOST,
        settings.OBSERVABILITY_WORKER_METRICS_PORT,
        health,
    )
    return health, server


def shutdown_observability() -> None:
    """进程退出时尽力刷新 Trace 与日志批次；失败不影响退出。"""

    try:
        from opentelemetry import trace

        provider = trace.get_tracer_provider()
        shutdown = getattr(provider, "shutdown", None)
        if callable(shutdown):
            shutdown()
    except Exception:  # noqa: BLE001 - 关闭阶段失败忽略
        pass
    flush_and_shutdown_log_export()
