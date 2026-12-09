"""OpenTelemetry Trace 初始化与跨进程上下文工具。

关键约定：
- 使用 W3C Trace Context（traceparent / tracestate）作为唯一传播格式。
- API 在创建 Run 时把当前 Span 的上下文写入数据库；Worker 读取后把
  执行 Span 挂到同一 Trace 下，因此一个 Run 从提交到执行共享一个 trace_id。
- 所有导出失败只会丢 Span，不会向上抛异常影响业务。
"""

from __future__ import annotations

import logging
import os
import socket
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from typing import Any
from uuid import UUID

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Link, Span, SpanKind, Status, StatusCode
from opentelemetry.util.types import Attributes

from app.core.config import settings

logger = logging.getLogger(__name__)

_INSTRUMENTATION_NAME = "after_sales_agent"
_INSTRUMENTATION_VERSION = "0.1.0"
_TRACEPARENT_MAX_LENGTH = 128
_TRACESTATE_MAX_LENGTH = 512
_ATTRIBUTE_MAX_LENGTH = 256

_PROPAGATOR = TraceContextTextMapPropagator()
_PROVIDER: TracerProvider | None = None


def build_resource(service_name: str) -> Resource:
    """构造统一 Resource：服务名与环境写入 Trace 与日志导出。"""

    return Resource.create(
        {
            "service.name": service_name,
            "service.version": _INSTRUMENTATION_VERSION,
            "service.instance.id": f"{socket.gethostname()}:{os.getpid()}",
            "deployment.environment": settings.OBSERVABILITY_ENVIRONMENT,
            "deployment.environment.name": settings.OBSERVABILITY_ENVIRONMENT,
        }
    )


def setup_tracing(service_name: str | None = None) -> TracerProvider | None:
    """按配置初始化 TracerProvider；关闭或失败时返回 None（保持空操作）。"""

    global _PROVIDER

    if _PROVIDER is not None:
        return _PROVIDER
    if not settings.OBSERVABILITY_TRACING_ENABLED:
        return None

    try:
        provider = TracerProvider(
            resource=build_resource(
                service_name or settings.OBSERVABILITY_SERVICE_NAME
            ),
            sampler=ParentBased(
                root=TraceIdRatioBased(settings.OBSERVABILITY_TRACE_SAMPLE_RATIO)
            ),
        )
        exporter = OTLPSpanExporter(
            endpoint=f"{settings.OBSERVABILITY_OTLP_ENDPOINT.rstrip('/')}/v1/traces",
            timeout=settings.OBSERVABILITY_EXPORT_TIMEOUT_SECONDS,
        )
        provider.add_span_processor(
            BatchSpanProcessor(
                exporter,
                max_queue_size=settings.OBSERVABILITY_TRACE_MAX_QUEUE_SIZE,
                max_export_batch_size=512,
                schedule_delay_millis=2000,
                export_timeout_millis=int(
                    settings.OBSERVABILITY_EXPORT_TIMEOUT_SECONDS * 1000
                ),
            )
        )
        trace.set_tracer_provider(provider)
        _PROVIDER = provider
        logger.info(
            "OpenTelemetry Trace 已启用：endpoint=%s service=%s",
            settings.OBSERVABILITY_OTLP_ENDPOINT,
            service_name or settings.OBSERVABILITY_SERVICE_NAME,
        )
        return provider
    except Exception:  # noqa: BLE001 - 观测初始化失败不得阻断业务
        logger.exception("OpenTelemetry Trace 初始化失败，按关闭处理。")
        return None


def get_tracer() -> trace.Tracer:
    return trace.get_tracer(_INSTRUMENTATION_NAME, _INSTRUMENTATION_VERSION)


def _normalize_attributes(attributes: dict[str, Any] | None) -> Attributes:
    """把业务属性转换成 OpenTelemetry 可接受类型，并截断过长字符串。"""

    if not attributes:
        return {}
    normalized: dict[str, Any] = {}
    for key, value in attributes.items():
        if value is None:
            continue
        if isinstance(value, UUID):
            value = str(value)
        elif isinstance(value, str):
            value = value[:_ATTRIBUTE_MAX_LENGTH]
        elif isinstance(value, bool | int | float):
            pass
        else:
            value = str(value)[:_ATTRIBUTE_MAX_LENGTH]
        normalized[str(key)] = value
    return normalized


@contextmanager
def span(
    name: str,
    *,
    attributes: dict[str, Any] | None = None,
    parent: Context | None = None,
    links: list[Link] | None = None,
    kind: SpanKind = SpanKind.INTERNAL,
    make_current: bool = True,
) -> Iterator[Span | None]:
    """开启一个业务 Span；追踪关闭时返回 None，调用方无需分支判断。

    ``make_current=True`` 时在该 Span 的上下文中执行 with 块，
    这样内部创建的 Node / Model / Tool Span 会自然成为它的子 Span。
    """

    span_object: Span | None = None
    try:
        span_object = get_tracer().start_span(
            name=name,
            context=parent,
            attributes=_normalize_attributes(attributes),
            links=links,
            kind=kind,
        )
    except Exception:  # noqa: BLE001 - 创建 Span 失败不得影响业务
        logger.debug("创建 Span 失败：%s", name, exc_info=True)

    # 异常记录与状态设置由本函数统一处理，避免 use_span 重复记录。
    attach = (
        trace.use_span(
            span_object,
            end_on_exit=False,
            record_exception=False,
            set_status_on_exception=False,
        )
        if span_object is not None and make_current
        else nullcontext()
    )

    try:
        with attach:
            yield span_object
    except BaseException as exc:
        if span_object is not None:
            try:
                span_object.record_exception(exc)
                span_object.set_status(Status(StatusCode.ERROR))
            except Exception:  # noqa: BLE001 - 记录异常失败不影响原始异常
                pass
        raise
    finally:
        if span_object is not None:
            try:
                span_object.end()
            except Exception:  # noqa: BLE001 - 结束 Span 失败不得影响业务
                pass


def end_span(span_object: Span | None, *, error: BaseException | None = None) -> None:
    """结束一个异步生命周期 Span（节点/模型/工具）。"""

    if span_object is None:
        return
    try:
        if error is not None:
            span_object.record_exception(error)
            span_object.set_status(Status(StatusCode.ERROR))
        span_object.end()
    except Exception:  # noqa: BLE001 - 结束 Span 失败不得影响业务
        pass


def set_span_attributes(
    span_object: Span | None = None, **attributes: Any
) -> None:
    """给指定 Span（缺省为当前 Span）补充属性，失败静默。"""

    target = span_object if span_object is not None else trace.get_current_span()
    if target is None:
        return
    for key, value in _normalize_attributes(attributes).items():
        try:
            target.set_attribute(key, value)
        except Exception:  # noqa: BLE001 - 属性写入失败不影响业务
            return


def current_trace_ids() -> tuple[str | None, str | None]:
    """返回当前 Span 的 (trace_id, span_id)，无效时返回 (None, None)。"""

    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None, None
    return (
        format(context.trace_id, "032x"),
        format(context.span_id, "016x"),
    )


def capture_trace_context() -> tuple[str | None, str | None]:
    """把当前 Span 上下文序列化为 W3C traceparent / tracestate。"""

    carrier: dict[str, str] = {}
    try:
        _PROPAGATOR.inject(carrier)
    except Exception:  # noqa: BLE001 - 注入失败等价于没有上下文
        return None, None

    trace_parent = carrier.get("traceparent")
    trace_state = carrier.get("tracestate")
    if not trace_parent or len(trace_parent) > _TRACEPARENT_MAX_LENGTH:
        return None, None
    if trace_state and len(trace_state) > _TRACESTATE_MAX_LENGTH:
        trace_state = trace_state[:_TRACESTATE_MAX_LENGTH]
    return trace_parent, trace_state or None


def context_from_trace_context(
    trace_parent: str | None, trace_state: str | None = None
) -> Context | None:
    """从持久化的 traceparent 还原父上下文；非法输入返回 None。"""

    if not trace_parent or len(trace_parent) > _TRACEPARENT_MAX_LENGTH:
        return None
    if trace_state and len(trace_state) > _TRACESTATE_MAX_LENGTH:
        trace_state = trace_state[:_TRACESTATE_MAX_LENGTH]

    carrier = {"traceparent": trace_parent}
    if trace_state:
        carrier["tracestate"] = trace_state
    try:
        context = _PROPAGATOR.extract(carrier)
    except Exception:  # noqa: BLE001 - 非法上下文不得影响业务
        return None
    if not trace.get_current_span(context).get_span_context().is_valid:
        return None
    return context


def link_from_context(context: Context | None, attributes=None) -> Link | None:
    """把父上下文转成 Span Link，用于表达异步/重试因果关系。"""

    if context is None:
        return None
    span_context = trace.get_current_span(context).get_span_context()
    if not span_context.is_valid:
        return None
    return Link(span_context, attributes=_normalize_attributes(attributes))


@contextmanager
def run_span(
    name: str,
    run,
    *,
    attributes: dict[str, Any] | None = None,
    kind: SpanKind = SpanKind.INTERNAL,
) -> Iterator[Span | None]:
    """以 Run 持久化的上下文为父 Span 执行业务操作。

    - 同一 Run 的 API 请求与 Worker 执行共享 trace_id；
    - attempt > 1 时额外挂一个 Link，显式表达“重试/恢复”的异步因果；
    - 上下文缺失或损坏时退化为独立 Trace，绝不阻断业务。
    """

    parent = context_from_trace_context(
        getattr(run, "trace_parent", None), getattr(run, "trace_state", None)
    )
    links: list[Link] | None = None
    if parent is not None and getattr(run, "attempt", 0) > 1:
        retry_link = link_from_context(parent, {"link.type": "retry_or_recovery"})
        if retry_link is not None:
            links = [retry_link]

    merged: dict[str, Any] = {
        "run_id": str(getattr(run, "id", "")),
        "tenant_id": str(getattr(run, "tenant_id", "")),
        "attempt": getattr(run, "attempt", None),
    }
    merged.update(attributes or {})

    with span(name, attributes=merged, parent=parent, links=links, kind=kind) as current:
        yield current
