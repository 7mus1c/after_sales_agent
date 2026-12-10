"""8.21 项目级可观测性测试。

覆盖：
- 结构化日志 JSON 字段、Trace 关联与敏感信息脱敏；
- W3C Trace Context 的持久化、跨进程还原与 Span 父子关系；
- API 请求指标、Worker/Agent 指标与 Label 基数约束；
- Liveness / Readiness / Worker 心跳；
- Trace 导出失败时业务不受影响。

关键链路使用真实 PostgreSQL；跨进程传播用独立 Python 进程读取同一数据库，
不依赖同进程的 ContextVar。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.observability.context import bind_request_context, bind_run_context
from app.observability.health import WorkerHealth, start_metrics_server, stop_metrics_server
from app.observability.heartbeat import HeartbeatLoop
from app.observability.logging_setup import (
    JsonFormatter,
    configure_structured_logging,
    redact_text,
    redact_value,
)
from app.observability.metrics import (
    AGENT_MODEL_CALLS,
    AGENT_TOOL_CALLS,
    HTTP_REQUESTS,
    REGISTRY,
    record_model_call,
    record_tool_call,
    render_metrics,
)
from app.observability.tracing import (
    capture_trace_context,
    context_from_trace_context,
    link_from_context,
    run_span,
    span,
)
from app.services import agent_run_service
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import NonRecordingSpan, SpanContext, use_span
from sqlalchemy import text
from tests.fixtures.database import TestSessionLocal

BACKEND_DIR = Path(__file__).resolve().parents[1]

# 允许出现的高基数关键字：任何业务指标都不允许把它们做成 Label。
FORBIDDEN_LABEL_KEYS = {
    "run_id",
    "tenant_id",
    "order_id",
    "trace_id",
    "span_id",
    "user_id",
    "ticket_id",
    "approval_id",
    "tool_execution_id",
}

_TEST_PROVIDER: TracerProvider | None = None
_TEST_EXPORTER: InMemorySpanExporter | None = None


def _ensure_test_provider() -> tuple[TracerProvider, InMemorySpanExporter]:
    """安装进程级测试 TracerProvider（只允许设置一次）。"""

    global _TEST_PROVIDER, _TEST_EXPORTER
    if _TEST_PROVIDER is None:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        trace.set_tracer_provider(provider)
        _TEST_PROVIDER = provider
        _TEST_EXPORTER = exporter
    assert _TEST_EXPORTER is not None
    return _TEST_PROVIDER, _TEST_EXPORTER


def _make_record(
    message: str,
    *,
    level: int = logging.INFO,
    exc_info=None,
    extra: dict | None = None,
) -> logging.LogRecord:
    record = logging.LogRecord(
        name="tests.observability",
        level=level,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=exc_info,
    )
    for key, value in (extra or {}).items():
        setattr(record, key, value)
    return record


# ---------------------------------------------------------------------------
# 日志：JSON 字段、Trace 关联与脱敏
# ---------------------------------------------------------------------------


def test_redact_text_removes_credentials():
    raw = (
        "Authorization: Bearer abc.def.ghi "
        'password="P@ssw0rd!" '
        "api_key=sk-live-1234567890 "
        "postgresql+asyncpg://app:db-secret@127.0.0.1:5432/after_sales "
        "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl"
    )

    redacted = redact_text(raw)

    for secret in (
        "abc.def.ghi",
        "P@ssw0rd!",
        "sk-live-1234567890",
        "db-secret",
        "eyJhbGciOiJIUzI1NiJ9",
    ):
        assert secret not in redacted
    assert "Bearer" not in redacted.replace("Bearer ***", "")
    assert "Authorization=***" in redacted
    assert "postgresql+asyncpg://app:***@" in redacted


def test_redact_value_hides_sensitive_keys_and_limits_depth():
    payload = {
        "password": "plain-text",
        "nested": {"api_key": "sk-secret", "note": "Authorization: Bearer xyz"},
        "items": ["cookie=session-token"],
    }

    redacted = redact_value(payload)

    assert redacted["password"] == "***"
    assert redacted["nested"]["api_key"] == "***"
    assert "xyz" not in redacted["nested"]["note"]
    assert "session-token" not in redacted["items"][0]


def test_json_logger_injects_trace_and_business_context():
    span_context = SpanContext(
        trace_id=int("ab" * 16, 16),
        span_id=int("cd" * 8, 16),
        is_remote=False,
    )
    with bind_request_context("req-123456"), bind_run_context(
        uuid4(), uuid4(), 2
    ), use_span(NonRecordingSpan(span_context), end_on_exit=False):
        payload = json.loads(
            JsonFormatter().format(_make_record("run started", extra={"event": "run.start"}))
        )

    assert payload["service"]
    assert payload["environment"]
    assert payload["request_id"] == "req-123456"
    assert payload["trace_id"] == "ab" * 16
    assert payload["span_id"] == "cd" * 8
    assert payload["attempt"] == 2
    assert payload["run_id"]
    assert payload["tenant_id"]
    assert payload["event"] == "run.start"
    assert payload["message"] == "run started"


def test_json_logger_keeps_exception_but_redacts_secrets():
    try:
        raise ValueError("连接失败：postgresql://app:db-secret@127.0.0.1/db")
    except ValueError:
        exc_info = sys.exc_info()

    payload = json.loads(JsonFormatter().format(_make_record("boom", exc_info=exc_info)))

    assert "Traceback" in payload["exception"]
    assert "boom" == payload["message"]
    assert "db-secret" not in payload["exception"]


def test_json_logger_redacts_secret_extra_keys():
    payload = json.loads(
        JsonFormatter().format(
            _make_record(
                "request",
                extra={
                    "password": "plain-secret",
                    "api_key": "secret-key",
                    "authorization": "Bearer secret-token",
                    "X-Api-Key": "secret-header",
                    "PASSWORD": "upper-secret",
                },
            )
        )
    )

    raw = json.dumps(payload, ensure_ascii=False)
    for secret in (
        "plain-secret",
        "secret-key",
        "secret-token",
        "secret-header",
        "upper-secret",
    ):
        assert secret not in raw
    assert payload["password"] == "***"
    assert payload["api_key"] == "***"
    assert payload["authorization"] == "***"
    assert payload["X-Api-Key"] == "***"
    assert payload["PASSWORD"] == "***"


def test_json_logger_redacts_nested_extra_dicts_and_lists():
    payload = json.loads(
        JsonFormatter().format(
            _make_record(
                "request",
                extra={
                    "meta": {
                        "password": "nested-secret",
                        "client": {
                            "client_secret": "client-secret",
                            "name": "demo-company",
                        },
                    },
                    "items": [
                        {"api_key": "list-secret"},
                        {"label": "正常列表字段"},
                    ],
                },
            )
        )
    )

    raw = json.dumps(payload, ensure_ascii=False)
    for secret in ("nested-secret", "client-secret", "list-secret"):
        assert secret not in raw
    assert payload["meta"]["password"] == "***"
    assert payload["meta"]["client"]["client_secret"] == "***"
    assert payload["meta"]["client"]["name"] == "demo-company"
    assert payload["items"][0]["api_key"] == "***"
    assert payload["items"][1]["label"] == "正常列表字段"


def test_json_logger_keeps_normal_extra_fields():
    payload = json.loads(
        JsonFormatter().format(
            _make_record(
                "request",
                extra={
                    "order_no": "SO-EVAL-0001",
                    "duration_ms": 12,
                    "user_note": "正常业务字段",
                },
            )
        )
    )

    assert payload["order_no"] == "SO-EVAL-0001"
    assert payload["duration_ms"] == 12
    assert payload["user_note"] == "正常业务字段"


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        ('{"password": "json-secret"}', "json-secret"),
        ('{"api_key": "json-key-secret"}', "json-key-secret"),
        ("{'authorization': 'Bearer py-secret'}", "py-secret"),
        ("password=kv-secret", "kv-secret"),
        ("api_key: kv-colon-secret", "kv-colon-secret"),
    ],
)
def test_redact_text_hides_serialized_secret_pairs(raw, secret):
    redacted = redact_text(raw)

    assert secret not in redacted
    assert "***" in redacted


def test_redact_text_keeps_json_shape_readable():
    redacted = redact_text('{"password": "json-secret", "order_no": "SO-1"}')

    assert '"password": "***"' in redacted
    assert '"order_no": "SO-1"' in redacted


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        ('{"user_password": "json-user-secret"}', "json-user-secret"),
        ('{"my-api-key": "json-dash-secret"}', "json-dash-secret"),
        ("{'service_access_token': 'py-token-secret'}", "py-token-secret"),
        (
            "app_database_url=postgresql://app:app-db-secret@db:5432/app",
            "app-db-secret",
        ),
        ("my-api-key: kv-dash-secret", "kv-dash-secret"),
        ('{"authorization": "Bearer prefix-bearer-secret"}', "prefix-bearer-secret"),
        ("client_secret=plain-client-secret", "plain-client-secret"),
    ],
)
def test_redact_text_handles_prefixed_secret_keys(raw, secret):
    redacted = redact_text(raw)

    assert secret not in redacted
    assert "***" in redacted


@pytest.mark.parametrize(
    "raw",
    [
        "order_no=SO-EVAL-0001",
        '{"order_no": "SO-EVAL-0001"}',
        "order_no: SO-EVAL-0001",
        "token_count=12",
        '{"cache": {"order_no": "SO-EVAL-0002"}}',
    ],
)
def test_redact_text_does_not_touch_normal_fields(raw):
    assert redact_text(raw) == raw


def test_exception_stack_prefixed_secret_keys_are_redacted():
    try:
        raise ValueError(
            '上游返回 {"user_password": "stack-user-secret", '
            '"service_access_token": "stack-token-secret"}'
        )
    except ValueError:
        exc_info = sys.exc_info()

    payload = json.loads(
        JsonFormatter().format(_make_record("boom", exc_info=exc_info))
    )

    assert "Traceback" in payload["exception"]
    assert "stack-user-secret" not in payload["exception"]
    assert "stack-token-secret" not in payload["exception"]


def test_json_logger_redacts_prefixed_secret_keys_in_message():
    payload = json.loads(
        JsonFormatter().format(
            _make_record(
                'payload {"user_password": "msg-user-secret", '
                '"my-api-key": "msg-dash-secret"}'
            )
        )
    )

    raw = json.dumps(payload, ensure_ascii=False)
    assert "msg-user-secret" not in raw
    assert "msg-dash-secret" not in raw


def test_exception_stack_json_secrets_are_redacted():
    try:
        raise ValueError(
            '下游返回 {"password": "stack-secret", "api_key": "stack-key"}'
        )
    except ValueError:
        exc_info = sys.exc_info()

    payload = json.loads(
        JsonFormatter().format(_make_record("boom", exc_info=exc_info))
    )

    assert "Traceback" in payload["exception"]
    assert "stack-secret" not in payload["exception"]
    assert "stack-key" not in payload["exception"]


def test_otlp_log_handler_uses_same_redacted_formatter():
    from app.observability.logging_setup import _OtlpJsonLogHandler

    class _StubLogger:
        def __init__(self) -> None:
            self.bodies: list[str] = []

        def emit(self, **kwargs) -> None:
            self.bodies.append(kwargs["body"])

    class _StubProvider:
        def __init__(self) -> None:
            self.logger = _StubLogger()

        def get_logger(self, name: str):
            return self.logger

    provider = _StubProvider()
    handler = _OtlpJsonLogHandler(provider)
    assert isinstance(handler.formatter, JsonFormatter)

    handler.emit(_make_record("request", extra={"password": "otlp-secret"}))

    assert provider.logger.bodies, "OTLP 处理器应发送日志"
    body = provider.logger.bodies[0]
    assert "otlp-secret" not in body
    assert json.loads(body)["password"] == "***"


def test_configure_structured_logging_installs_json_formatter():
    configure_structured_logging("after-sales-agent-test")

    root = logging.getLogger()
    formatters = [
        handler.formatter
        for handler in root.handlers
        if isinstance(handler, logging.StreamHandler)
    ]
    assert any(isinstance(item, JsonFormatter) for item in formatters)


# ---------------------------------------------------------------------------
# Trace：持久化、跨进程还原与父 Span 关系
# ---------------------------------------------------------------------------


def test_capture_and_restore_trace_context():
    provider, _ = _ensure_test_provider()
    tracer = provider.get_tracer("tests")

    with tracer.start_as_current_span("api.request") as api_span:
        trace_parent, trace_state = capture_trace_context()
        expected_trace_id = api_span.get_span_context().trace_id

    assert trace_parent and trace_parent.startswith("00-")
    restored = context_from_trace_context(trace_parent, trace_state)
    assert restored is not None
    assert (
        trace.get_current_span(restored).get_span_context().trace_id
        == expected_trace_id
    )
    assert link_from_context(restored).context.trace_id == expected_trace_id

    # 非法上下文必须安全退化为 None，而不是抛异常。
    assert context_from_trace_context("not-a-traceparent") is None
    assert context_from_trace_context(None) is None


def test_capture_without_active_span_returns_none():
    assert capture_trace_context() == (None, None)


def test_run_span_is_child_of_persisted_api_span_and_links_retry():
    provider, exporter = _ensure_test_provider()
    tracer = provider.get_tracer("tests")

    with tracer.start_as_current_span("api.request") as api_span:
        trace_parent, trace_state = capture_trace_context()
        api_trace_id = api_span.get_span_context().trace_id
        api_span_id = api_span.get_span_context().span_id

    run = SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        attempt=2,
        trace_parent=trace_parent,
        trace_state=trace_state,
    )
    with run_span("run.execute", run):
        pass

    finished = exporter.get_finished_spans()
    worker_span = finished[-1]
    assert worker_span.context.trace_id == api_trace_id
    assert worker_span.parent is not None
    assert worker_span.parent.span_id == api_span_id
    assert worker_span.attributes["run_id"] == str(run.id)
    assert worker_span.attributes["attempt"] == 2
    # attempt > 1 时额外用 Link 表达异步重试/恢复关系。
    assert len(worker_span.links) == 1
    assert worker_span.links[0].context.trace_id == api_trace_id
    assert worker_span.links[0].context.span_id == api_span_id


@pytest.mark.asyncio
async def test_trace_context_persisted_to_database(test_tenant, test_user):
    provider, _ = _ensure_test_provider()
    tracer = provider.get_tracer("tests")

    with tracer.start_as_current_span("api.request") as api_span:
        trace_parent, trace_state = capture_trace_context()
        expected_trace_id = api_span.get_span_context().trace_id
        async with TestSessionLocal() as db:
            run = await agent_run_service.enqueue_run(
                db,
                test_tenant["id"],
                test_user["id"],
                "查询订单物流",
                None,
                trace_parent=trace_parent,
                trace_state=trace_state,
            )

    async with TestSessionLocal() as db:
        stored = await db.get(type(run), run.id)
    assert stored is not None
    assert stored.trace_parent == trace_parent
    restored = context_from_trace_context(stored.trace_parent, stored.trace_state)
    assert restored is not None
    assert (
        trace.get_current_span(restored).get_span_context().trace_id
        == expected_trace_id
    )


WORKER_PROBE_SCRIPT = r"""
import asyncio
import json
import sys
from uuid import UUID

from app.db.session import AsyncSessionLocal
from app.models.agent_run import AgentRun
from app.observability.tracing import context_from_trace_context, run_span
from opentelemetry import trace


async def main(run_id: str) -> None:
    async with AsyncSessionLocal() as db:
        run = await db.get(AgentRun, UUID(run_id))
        if run is None:
            print(json.dumps({"error": "run_not_found"}))
            return
        parent = context_from_trace_context(run.trace_parent, run.trace_state)
        parent_context = trace.get_current_span(parent).get_span_context()
        with run_span("run.execute", run):
            pass
        print(
            json.dumps(
                {
                    "run_id": str(run.id),
                    "attempt": run.attempt,
                    "parent_valid": parent_context.is_valid,
                    "trace_id": format(parent_context.trace_id, "032x")
                    if parent_context.is_valid
                    else None,
                }
            )
        )


asyncio.run(main(sys.argv[1]))
"""


def _probe_env() -> dict[str, str]:
    env = os.environ.copy()
    env["DATABASE_URL"] = settings.TEST_DATABASE_URL
    env["OBSERVABILITY_TRACING_ENABLED"] = "false"
    env["OBSERVABILITY_LOG_EXPORT_ENABLED"] = "false"
    env["LANGSMITH_TRACING"] = "false"
    env.setdefault("PYTHONPATH", str(BACKEND_DIR))
    return env


async def _run_worker_probe(run_id: UUID) -> dict:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        WORKER_PROBE_SCRIPT,
        str(run_id),
        cwd=str(BACKEND_DIR),
        env=_probe_env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=90)
    assert process.returncode == 0, stderr.decode()[-2000:]
    lines = [line for line in stdout.decode().splitlines() if line.strip().startswith("{")]
    assert lines, stdout.decode()[-2000:]
    return json.loads(lines[-1])


@pytest.mark.asyncio
async def test_cross_process_trace_propagation_and_worker_restart(test_tenant, test_user):
    trace_id_hex = uuid4().hex
    span_id_hex = uuid4().hex[:16]
    trace_parent = f"00-{trace_id_hex}-{span_id_hex}-01"

    async with TestSessionLocal() as db:
        run = await agent_run_service.enqueue_run(
            db,
            test_tenant["id"],
            test_user["id"],
            "查询订单",
            None,
            trace_parent=trace_parent,
            trace_state=None,
        )

    # 第一个独立进程：模拟 Worker 读取持久化上下文。
    first = await _run_worker_probe(run.id)
    assert first["run_id"] == str(run.id)
    assert first["parent_valid"] is True
    assert first["trace_id"] == trace_id_hex

    # 模拟 Worker 重启 + 新一轮尝试：attempt 增加但 Trace 关联保持不变。
    async with TestSessionLocal.begin() as db:
        await db.execute(
            text(
                "UPDATE agent_runs SET status = 'running', attempt = attempt + 1, "
                "execution_token = execution_token + 1 WHERE id = :run_id"
            ),
            {"run_id": str(run.id)},
        )

    second = await _run_worker_probe(run.id)
    assert second["parent_valid"] is True
    assert second["trace_id"] == trace_id_hex
    assert second["attempt"] == first["attempt"] + 1


@pytest.mark.asyncio
async def test_recovery_task_keeps_trace_context(test_tenant, test_user):
    trace_id_hex = uuid4().hex
    trace_parent = f"00-{trace_id_hex}-{uuid4().hex[:16]}-01"

    async with TestSessionLocal() as db:
        run = await agent_run_service.enqueue_run(
            db,
            test_tenant["id"],
            test_user["id"],
            "查询订单",
            None,
            trace_parent=trace_parent,
        )
    async with TestSessionLocal.begin() as db:
        # 直接模拟 Worker 已领取且租约到期，避免领取到其他测试遗留的排队 Run。
        await db.execute(
            text(
                "UPDATE agent_runs SET status = 'running', attempt = attempt + 1, "
                "execution_token = execution_token + 1, "
                "deadline_at = clock_timestamp() - interval '1 second' "
                "WHERE id = :run_id"
            ),
            {"run_id": str(run.id)},
        )

    async with TestSessionLocal.begin() as db:
        expired = await agent_run_service.expire_runs(db)
    assert expired >= 1

    async with TestSessionLocal() as db:
        updated = await db.get(type(run), run.id)
        recovery = await db.scalar(
            text("SELECT count(*) FROM recovery_tasks WHERE run_id = :run_id"),
            {"run_id": str(run.id)},
        )
    assert updated is not None
    assert updated.status == "recovering"
    assert recovery >= 1

    probe = await _run_worker_probe(run.id)
    assert probe["trace_id"] == trace_id_hex


@pytest.mark.asyncio
async def test_tool_span_can_resolve_tool_execution_id(test_tenant, test_user):
    from app.agents.ticket_agent.application import _lookup_tool_execution_id

    async with TestSessionLocal() as db:
        run = await agent_run_service.enqueue_run(
            db, test_tenant["id"], test_user["id"], "创建退款草稿", None
        )

    execution_id = uuid4()
    async with TestSessionLocal.begin() as db:
        await db.execute(
            text(
                "INSERT INTO tool_executions "
                "(id, tenant_id, run_id, attempt, tool_call_id, tool_name, status, "
                " input_snapshot) VALUES "
                "(:id, :tenant_id, :run_id, :attempt, :tool_call_id, :tool_name, "
                " 'running', CAST(:input AS jsonb))"
            ),
            {
                "id": str(execution_id),
                "tenant_id": str(test_tenant["id"]),
                "run_id": str(run.id),
                "attempt": run.attempt,
                "tool_call_id": "call-1",
                "tool_name": "create_refund_tool",
                "input": json.dumps({"order_id": str(uuid4()), "reason": "test"}),
            },
        )

    resolved = await _lookup_tool_execution_id(
        TestSessionLocal, run.id, run.attempt, "call-1"
    )
    assert resolved == str(execution_id)
    assert (
        await _lookup_tool_execution_id(
            TestSessionLocal, run.id, run.attempt, "missing"
        )
        is None
    )


# ---------------------------------------------------------------------------
# 指标：真实业务写入、Label 基数约束
# ---------------------------------------------------------------------------


def test_metric_definitions_do_not_use_high_cardinality_labels():
    for metric in REGISTRY.collect():
        if not metric.name.startswith("after_sales_"):
            continue
        for sample in metric.samples:
            assert not (set(sample.labels) & FORBIDDEN_LABEL_KEYS), (
                metric.name,
                sample.labels,
            )


def test_metric_helpers_record_model_and_tool_calls():
    provider = "deepseek"
    model = "deepseek-chat"
    before_model = AGENT_MODEL_CALLS.labels(
        provider=provider, model=model, status="succeeded"
    )._value.get()

    record_model_call(
        provider=provider,
        model=model,
        status="succeeded",
        duration_seconds=0.42,
        tokens=(10, 20, 30),
    )
    record_tool_call(
        tool_name="get_order_tool", status="succeeded", duration_seconds=0.05
    )

    after_model = AGENT_MODEL_CALLS.labels(
        provider=provider, model=model, status="succeeded"
    )._value.get()
    assert after_model == before_model + 1

    body, content_type = render_metrics()
    assert content_type.startswith("text/plain")
    text_body = body.decode()
    assert "after_sales_agent_model_calls_total" in text_body
    assert "after_sales_agent_tool_calls_total" in text_body
    assert 'tool_name="get_order_tool"' in text_body
    assert "after_sales_agent_tool_calls_total" in text_body
    assert AGENT_TOOL_CALLS.labels(
        tool_name="get_order_tool", status="succeeded"
    )._value.get() >= 1


@pytest.mark.asyncio
async def test_api_request_metrics_and_request_id(client):
    response = await client.get("/health")
    assert response.status_code == 200

    samples = HTTP_REQUESTS._metrics
    matched = [
        key
        for key in samples
        if key[1] == "/health" and key[0] == "GET"
    ]
    assert matched, samples

    identified = await client.get("/health", headers={"X-Request-ID": "req-abc-123"})
    assert identified.headers["X-Request-ID"] == "req-abc-123"
    generated = await client.get("/health")
    assert generated.headers["X-Request-ID"]


# ---------------------------------------------------------------------------
# 健康检查与 Worker 心跳
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_liveness_and_readiness(client):
    live = await client.get("/health/live")
    assert live.status_code == 200
    assert live.json()["status"] == "ok"

    ready = await client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["checks"]["database"] == "up"


@pytest.mark.asyncio
async def test_readiness_returns_503_when_database_unavailable(client, monkeypatch):
    async def broken_report(engine):
        return False, {"status": "unavailable", "checks": {"database": "down"}}

    monkeypatch.setattr("app.main.readiness_report", broken_report)

    response = await client.get("/health/ready")
    assert response.status_code == 503


def test_worker_health_heartbeat():
    health = WorkerHealth(max_age_seconds=5)
    assert health.is_alive() is False

    health.beat()
    assert health.is_alive() is True

    health._last_heartbeat = time.time() - 10
    assert health.is_alive() is False
    assert health.snapshot()["status"] == "stale"


def test_worker_metrics_and_health_endpoints():
    health = WorkerHealth(max_age_seconds=30)
    health.beat()
    server = start_metrics_server("127.0.0.1", 0, health)
    assert server is not None
    port = server.server_address[1]
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/healthz", timeout=5
        ) as response:
            assert response.status == 200
            assert json.loads(response.read())["status"] == "ok"

        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/metrics", timeout=5
        ) as response:
            body = response.read().decode()
        assert "after_sales_worker_alive" in body
    finally:
        stop_metrics_server(server)


@pytest.mark.asyncio
async def test_heartbeat_keeps_worker_alive_during_long_task():
    """执行时间远超健康阈值的长任务时，心跳任务仍然持续更新。"""

    health = WorkerHealth(max_age_seconds=0.2)
    loop = HeartbeatLoop(health, interval_seconds=0.02)
    await loop.start()
    server = start_metrics_server("127.0.0.1", 0, health)
    assert server is not None
    port = server.server_address[1]
    try:
        first_heartbeat = health.last_heartbeat
        # 模拟长任务：总耗时约 0.75 秒，远超 0.2 秒的健康阈值。
        for _ in range(15):
            await asyncio.sleep(0.05)
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/healthz", timeout=5
            ) as response:
                assert response.status == 200
            assert REGISTRY.get_sample_value("after_sales_worker_alive") == 1.0

        assert health.is_alive() is True
        assert health.last_heartbeat > first_heartbeat
        heartbeat_metric = REGISTRY.get_sample_value(
            "after_sales_worker_last_heartbeat_timestamp_seconds"
        )
        assert heartbeat_metric is not None
        assert heartbeat_metric >= first_heartbeat
    finally:
        await loop.stop()
        stop_metrics_server(server)


@pytest.mark.asyncio
async def test_heartbeat_stops_after_cancel_and_reports_stale():
    health = WorkerHealth(max_age_seconds=0.1)
    loop = HeartbeatLoop(health, interval_seconds=0.02)
    await loop.start()
    server = start_metrics_server("127.0.0.1", 0, health)
    assert server is not None
    port = server.server_address[1]
    try:
        await asyncio.sleep(0.15)
        assert health.is_alive() is True

        await loop.stop()
        stopped_heartbeat = health.last_heartbeat
        assert loop.running is False
        assert REGISTRY.get_sample_value("after_sales_worker_alive") == 0.0

        # 取消后不再有心跳，超过阈值后健康状态变为 stale。
        await asyncio.sleep(0.2)
        assert health.last_heartbeat == stopped_heartbeat
        assert health.is_alive() is False
        assert health.snapshot()["status"] == "stale"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/healthz", timeout=5
            )
        assert excinfo.value.code == 503
    finally:
        stop_metrics_server(server)


@pytest.mark.asyncio
async def test_heartbeat_task_survives_beat_errors(monkeypatch):
    """心跳内部异常只记录日志，任务与 Worker 都不退出。"""

    health = WorkerHealth(max_age_seconds=1)
    original_beat = health.beat
    calls = {"count": 0}

    def flaky_beat() -> None:
        calls["count"] += 1
        if calls["count"] % 2 == 0:
            raise RuntimeError("metrics backend unavailable")
        original_beat()

    monkeypatch.setattr(health, "beat", flaky_beat)
    loop = HeartbeatLoop(health, interval_seconds=0.01)
    await loop.start()
    try:
        await asyncio.sleep(0.12)
        assert calls["count"] > 3
        assert loop.running is True
        assert health.is_alive() is True
    finally:
        await loop.stop()


# ---------------------------------------------------------------------------
# 导出失败隔离
# ---------------------------------------------------------------------------


def test_span_export_failure_does_not_break_business():
    _, exporter = _ensure_test_provider()

    def broken_export(spans):
        raise RuntimeError("collector unavailable")

    original = exporter.export
    exporter.export = broken_export  # type: ignore[method-assign]
    try:
        executed = False
        with span("run.execute", attributes={"run_id": str(uuid4())}):
            executed = True
            body, _ = render_metrics()
            assert body
        assert executed is True
    finally:
        exporter.export = original  # type: ignore[method-assign]

    # 导出恢复后新 Span 仍能正常生成。
    with span("run.complete", attributes={"run_id": str(uuid4())}):
        pass
    assert any(item.name == "run.complete" for item in exporter.get_finished_spans())


def test_span_with_invalid_context_still_executes():
    run = SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        attempt=1,
        trace_parent="garbage",
        trace_state=None,
    )
    with run_span("run.execute", run):
        executed = True
    assert executed
