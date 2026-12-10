"""结构化 JSON 日志与敏感信息脱敏。

要求：
- API 与 Worker 统一 JSON 字段，可通过 trace_id 关联。
- Authorization、Cookie、密码、API Key、JWT、数据库连接串等一律脱敏。
- 日志始终写入 stdout；Collector 可用时额外通过 OTLP 推送日志。
"""

from __future__ import annotations

import json
import logging as std_logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

from app.core.config import settings
from app.observability.context import current_run_context
from app.observability.tracing import current_trace_ids

REDACTED = "***"

# 常见的“键=值”敏感字段。只匹配真正带分隔符的形式，避免误伤普通英文单词。
_SECRET_FIELD_PATTERN = (
    r"(?:authorization|proxy[-_]authorization|set[-_]cookie|cookie|x[-_]api[-_]key"
    r"|api[-_]?key|apikey|password|passwd|pwd|secret|client[-_]secret"
    r"|access[-_]token|refresh[-_]token|id[-_]token|token|jwt|session[-_]id"
    r"|database[-_]url|db[-_]password)"
)

# 敏感键主体：允许常见前缀（user_password / my-api-key / service_access_token
# / app_database_url 等），前缀必须以 `_` 或 `-` 分隔。
# 结构化字段判断与文本脱敏共用这一份规则，避免两条路径不一致。
_SECRET_KEY_BODY = (
    r"(?:[a-z0-9]+[-_])*(?:" + _SECRET_FIELD_PATTERN + r")"
)

# 字段名判定：整串命中敏感键主体。
_SECRET_KEY_RE = re.compile(rf"(?i)^{_SECRET_KEY_BODY}$")

# 文本中的“键: 值”与“键=值”；键允许被引号包裹（JSON / Python 字典），
# 值允许被引号包裹，从而覆盖 {"password": "xxx"} 这类序列化形式。
_KEY_VALUE_RE = re.compile(
    r"(?i)(?P<prefix>[\"']?\b"
    + _SECRET_KEY_BODY
    + r"\b[\"']?)(?P<sep>\s*[:=]\s*)"
    + r"""(?P<value>"[^"]*"|'[^']*'|[^\s,;}\]"']+)"""
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b")
_URL_CREDENTIALS_RE = re.compile(
    r"(?i)\b(postgresql|postgres|redis|amqp|mysql)(\+\w+)?://([^:/\s]+):([^@/\s]+)@"
)

# 单条日志字段的最大长度：避免把整段模型输入/输出写进日志。
_MAX_FIELD_LENGTH = 512

_SERVICE = settings.OBSERVABILITY_SERVICE_NAME
_CONFIGURED = False
_LOG_EXPORT_PROVIDER = None
_LOG_EXPORT_HANDLER: std_logging.Handler | None = None

_RESERVED_RECORD_KEYS = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "taskName",
        "message",
        "asctime",
    }
)


def is_secret_key(key: Any) -> bool:
    """判断字段名本身是否是敏感键（大小写、下划线、连字符形式都识别）。"""

    key_text = str(key).strip()
    if not key_text:
        return False
    return bool(_SECRET_KEY_RE.fullmatch(key_text))


def _replace_secret_pair(match: re.Match[str]) -> str:
    """保留键名与分隔符风格，只替换敏感值，兼顾可读性与安全。"""

    key = match.group("prefix")
    separator = match.group("sep")
    value = match.group("value")
    # 键被引号包裹时保持原始分隔符（JSON / Python 字典形态），否则统一为 `=`。
    if not key.endswith(("\"", "'")):
        separator = "="
    if value[:1] in ("\"", "'"):
        quote = value[0]
        return f"{key}{separator}{quote}{REDACTED}{quote}"
    return f"{key}{separator}{REDACTED}"


def redact_text(value: str) -> str:
    """对任意文本做敏感信息脱敏，返回可安全写入日志的内容。"""

    if not isinstance(value, str):
        value = str(value)

    value = _JWT_RE.sub(REDACTED, value)
    value = _SK_RE.sub(REDACTED, value)
    value = _BEARER_RE.sub(f"Bearer {REDACTED}", value)
    value = _URL_CREDENTIALS_RE.sub(
        lambda match: (
            f"{match.group(1)}{match.group(2) or ''}://{match.group(3)}:{REDACTED}@"
        ),
        value,
    )
    value = _KEY_VALUE_RE.sub(_replace_secret_pair, value)
    return value


def redact_value(value: Any, *, depth: int = 0) -> Any:
    """递归脱敏结构化字段；控制深度与长度，避免日志膨胀。"""

    if depth > 4:
        return REDACTED
    if isinstance(value, str):
        return redact_text(value[:_MAX_FIELD_LENGTH])
    if isinstance(value, bool | int | float) or value is None:
        return value
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            key_text = str(key)
            if is_secret_key(key_text):
                result[key_text] = REDACTED
            else:
                result[key_text] = redact_value(item, depth=depth + 1)
        return result
    if isinstance(value, list | tuple | set):
        return [redact_value(item, depth=depth + 1) for item in list(value)[:20]]
    return redact_text(str(value))[:_MAX_FIELD_LENGTH]


def redact_field(key: str, value: Any) -> Any:
    """脱敏单个结构化字段：先看字段名，再看字段值。"""

    if is_secret_key(key):
        return REDACTED
    return redact_value(value)


class JsonFormatter(std_logging.Formatter):
    """把日志记录序列化为固定字段的 JSON，并注入 Trace 与业务上下文。"""

    def format(self, record: std_logging.LogRecord) -> str:
        trace_id, span_id = current_trace_ids()
        context = current_run_context()
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "service": _SERVICE,
            "environment": settings.OBSERVABILITY_ENVIRONMENT,
            "request_id": context["request_id"],
            "trace_id": trace_id,
            "span_id": span_id,
            "run_id": context["run_id"],
            "tenant_id": context["tenant_id"],
            "attempt": context["attempt"],
            "event": None,
            "message": redact_text(record.getMessage()),
        }

        for key, value in record.__dict__.items():
            if key in _RESERVED_RECORD_KEYS or key.startswith("_"):
                continue
            if key == "event":
                payload["event"] = redact_value(value)
                continue
            if key in payload and payload[key] is not None:
                # 显式 extra 优先于上下文默认值，但不覆盖已经存在的非空上下文。
                continue
            # 字段名本身是敏感键时整体丢弃值，不能只看字段内容。
            payload[key] = redact_field(key, value)

        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))

        return json.dumps(payload, ensure_ascii=False, default=str)


def _reset_handlers(logger: std_logging.Logger, handler: std_logging.Handler) -> None:
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
    logger.addHandler(handler)
    logger.propagate = False


def configure_structured_logging(service: str | None = None) -> None:
    """配置全局 JSON 日志；重复调用是安全的（热重载 / 测试）。"""

    global _SERVICE, _CONFIGURED
    if service:
        _SERVICE = service

    level = getattr(std_logging, settings.OBSERVABILITY_LOG_LEVEL.upper(), std_logging.INFO)
    formatter = JsonFormatter()

    root = std_logging.getLogger()
    root.setLevel(level)
    for existing in list(root.handlers):
        root.removeHandler(existing)
    handler = std_logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root.addHandler(handler)

    # uvicorn 默认自带 handler 且不向上传播，这里统一改写成 JSON。
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        _reset_handlers(std_logging.getLogger(name), std_logging.StreamHandler(sys.stdout))
        std_logging.getLogger(name).handlers[0].setFormatter(formatter)
        std_logging.getLogger(name).setLevel(level)

    _CONFIGURED = True
    install_log_export()


class _OtlpJsonLogHandler(std_logging.Handler):
    """把与 stdout 完全一致的 JSON 日志行通过 OTLP 发送。

    Loki 使用原生 OTLP 端点时会把 LogRecord.Body 直接作为日志行，
    因此 Loki 中看到的字段与本地 stdout 完全相同（含 trace_id / run_id）。
    """

    def __init__(self, provider) -> None:
        super().__init__()
        self._logger = provider.get_logger("after_sales_agent")
        self.setFormatter(JsonFormatter())

    def emit(self, record: std_logging.LogRecord) -> None:
        try:
            from opentelemetry import trace as otel_trace
            from opentelemetry.logs import SeverityNumber

            severity = {
                std_logging.DEBUG: SeverityNumber.DEBUG,
                std_logging.INFO: SeverityNumber.INFO,
                std_logging.WARNING: SeverityNumber.WARN,
                std_logging.ERROR: SeverityNumber.ERROR,
                std_logging.CRITICAL: SeverityNumber.FATAL,
            }.get(record.levelno, SeverityNumber.INFO)

            self._logger.emit(
                timestamp=int(record.created * 1_000_000_000),
                context=otel_trace.set_span_in_context(
                    otel_trace.get_current_span()
                ),
                severity_number=severity,
                severity_text=record.levelname,
                # 已脱敏的 JSON 字符串，保证 Loki 与 stdout 字段一致。
                body=self.format(record),
                attributes={
                    "service": _SERVICE,
                    "environment": settings.OBSERVABILITY_ENVIRONMENT,
                },
            )
        except Exception:  # noqa: BLE001 - 日志导出失败不得影响业务线程
            return


def install_log_export() -> None:
    """按配置把日志额外通过 OTLP 发给 Collector；任何失败都只记警告。"""

    global _LOG_EXPORT_PROVIDER, _LOG_EXPORT_HANDLER

    if _LOG_EXPORT_HANDLER is not None:
        return
    if not (
        settings.OBSERVABILITY_TRACING_ENABLED
        and settings.OBSERVABILITY_LOG_EXPORT_ENABLED
    ):
        return

    try:
        from opentelemetry.exporter.otlp.proto.http.log_exporter import (
            OTLPLogExporter,
        )
        from opentelemetry.sdk.logs import LoggerProvider
        from opentelemetry.sdk.logs.export import BatchLogRecordProcessor

        from app.observability.tracing import build_resource

        provider = LoggerProvider(resource=build_resource(_SERVICE))
        exporter = OTLPLogExporter(
            endpoint=f"{settings.OBSERVABILITY_OTLP_ENDPOINT.rstrip('/')}/v1/logs",
            timeout=settings.OBSERVABILITY_EXPORT_TIMEOUT_SECONDS,
        )
        provider.add_log_record_processor(
            BatchLogRecordProcessor(
                exporter,
                max_queue_size=settings.OBSERVABILITY_TRACE_MAX_QUEUE_SIZE,
            )
        )
        handler = _OtlpJsonLogHandler(provider)
        std_logging.getLogger().addHandler(handler)
        _LOG_EXPORT_PROVIDER = provider
        _LOG_EXPORT_HANDLER = handler
    except Exception:  # noqa: BLE001 - 日志导出失败不得阻断业务
        std_logging.getLogger(__name__).warning(
            "OTLP 日志导出初始化失败，仅保留 stdout 结构化日志。", exc_info=True
        )


def flush_and_shutdown_log_export() -> None:
    """在进程退出时尽力刷新日志批次；失败忽略。"""

    global _LOG_EXPORT_PROVIDER, _LOG_EXPORT_HANDLER

    if _LOG_EXPORT_HANDLER is not None:
        try:
            std_logging.getLogger().removeHandler(_LOG_EXPORT_HANDLER)
        except Exception:  # noqa: BLE001 - 关闭阶段失败不影响退出
            pass
        _LOG_EXPORT_HANDLER = None
    if _LOG_EXPORT_PROVIDER is not None:
        try:
            _LOG_EXPORT_PROVIDER.shutdown()
        except Exception:  # noqa: BLE001 - 关闭阶段失败不影响退出
            pass
        _LOG_EXPORT_PROVIDER = None
