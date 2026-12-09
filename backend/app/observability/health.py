"""健康检查、依赖探测与 Worker 指标/健康 HTTP 服务。

健康检查只做只读探测：不触发退款、审批或其他业务副作用。
观测基础设施（Collector / Tempo / Loki / Prometheus / Grafana）永远不参与
Liveness 与 Readiness 判定，避免观测故障拖垮业务。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from sqlalchemy import text

from app.core.config import settings
from app.observability.metrics import (
    APP_READY,
    render_metrics,
    set_dependency_up,
)

logger = logging.getLogger(__name__)

_DEFAULT_PROBE_TIMEOUT_SECONDS = 3.0
_DEFAULT_REDIS_HOST = "127.0.0.1"
_DEFAULT_REDIS_PORT = 6379


class WorkerHealth:
    """Worker 心跳状态：主循环每轮 beat()，HTTP 健康端点据此判定存活。"""

    def __init__(self, max_age_seconds: float = 30.0) -> None:
        self._max_age_seconds = max_age_seconds
        self._started_at = time.time()
        self._last_heartbeat = 0.0

    def beat(self) -> None:
        self._last_heartbeat = time.time()

    @property
    def last_heartbeat(self) -> float:
        return self._last_heartbeat

    @property
    def started_at(self) -> float:
        return self._started_at

    def is_alive(self) -> bool:
        if self._last_heartbeat <= 0:
            return False
        return (time.time() - self._last_heartbeat) <= self._max_age_seconds

    def snapshot(self) -> dict:
        return {
            "status": "ok" if self.is_alive() else "stale",
            "started_at": self._started_at,
            "last_heartbeat": self._last_heartbeat,
            "max_age_seconds": self._max_age_seconds,
        }


async def probe_database(engine) -> bool:
    """执行 SELECT 1 探测 PostgreSQL；不读写任何业务表。"""

    if engine is None:
        return False
    try:
        async with asyncio.timeout(_DEFAULT_PROBE_TIMEOUT_SECONDS):
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
        return True
    except Exception:  # noqa: BLE001 - 探测失败只记录状态，不抛出
        return False


def redis_endpoint() -> tuple[str, int]:
    """解析 Redis 地址；未配置时回退到本地默认端口。"""

    raw = (settings.REDIS_URL or "").strip()
    if not raw:
        return _DEFAULT_REDIS_HOST, _DEFAULT_REDIS_PORT
    parsed = urlsplit(raw if "://" in raw else f"//{raw}")
    host = parsed.hostname or _DEFAULT_REDIS_HOST
    return host, parsed.port or _DEFAULT_REDIS_PORT


async def probe_redis() -> bool:
    """TCP + PING 探测 Redis；Redis 当前不承载业务，只做状态展示。"""

    host, port = redis_endpoint()
    writer = None
    try:
        async with asyncio.timeout(_DEFAULT_PROBE_TIMEOUT_SECONDS):
            reader, writer = await asyncio.open_connection(host, port)
            writer.write(b"PING\r\n")
            await writer.drain()
            reply = await reader.read(64)
        # 任何服务端回应（含 -NOAUTH）都说明 Redis 进程可用。
        return bool(reply)
    except Exception:  # noqa: BLE001
        return False
    finally:
        if writer is not None:
            try:
                writer.close()
            except Exception:  # noqa: BLE001 - 关闭失败忽略
                pass


async def probe_dependencies(engine) -> dict[str, bool]:
    """探测关键依赖并写入 Prometheus Gauge。"""

    database_ok = await probe_database(engine)
    redis_ok = await probe_redis()
    set_dependency_up("postgres", database_ok)
    set_dependency_up("redis", redis_ok)
    return {"database": database_ok, "redis": redis_ok}


async def readiness_report(engine) -> tuple[bool, dict]:
    """Readiness：数据库是硬依赖，Redis 只展示状态不阻断启动。"""

    checks = await probe_dependencies(engine)
    ready = checks["database"]
    try:
        APP_READY.set(1 if ready else 0)
    except Exception:  # noqa: BLE001
        pass
    return ready, {
        "status": "ok" if ready else "unavailable",
        "checks": {
            "database": "up" if checks["database"] else "down",
            "redis": "up" if checks["redis"] else "down",
        },
        "service": settings.OBSERVABILITY_SERVICE_NAME,
        "environment": settings.OBSERVABILITY_ENVIRONMENT,
    }


async def dependency_probe_loop(engine) -> None:
    """周期性探测依赖；异常只记录日志，任务本身不退出。"""

    interval = settings.OBSERVABILITY_HEALTH_INTERVAL_SECONDS
    while True:
        try:
            await probe_dependencies(engine)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 探测循环不得影响业务
            logger.debug("依赖探测失败", exc_info=True)
        await asyncio.sleep(interval)


class _MetricsHandler(BaseHTTPRequestHandler):
    """Worker 的 /metrics 与 /healthz；仅监听回环地址。"""

    health: WorkerHealth | None = None
    server_version = "after-sales-observability"
    sys_version = ""

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        path = urlsplit(self.path).path
        if path == "/metrics":
            body, content_type = render_metrics()
            self._respond(200, body, content_type)
            return
        if path in ("/healthz", "/health"):
            health = self.health
            alive = bool(health and health.is_alive())
            payload = (
                health.snapshot()
                if health is not None
                else {"status": "unknown"}
            )
            self._respond(
                200 if alive else 503,
                json.dumps(payload).encode("utf-8"),
                "application/json",
            )
            return
        self._respond(404, b"not found", "text/plain")

    def _respond(self, status: int, body: bytes, content_type: str) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:  # noqa: BLE001 - 客户端断开不影响 Worker
            pass

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        """关闭默认访问日志，避免每条抓取产生噪声。"""


def start_metrics_server(
    host: str, port: int, health: WorkerHealth
) -> ThreadingHTTPServer | None:
    """在守护线程启动指标服务；端口占用时只告警，绝不阻断 Worker。"""

    handler = type("MetricsHandler", (_MetricsHandler,), {"health": health})
    try:
        server = ThreadingHTTPServer((host, port), handler)
        server.daemon_threads = True
        thread = threading.Thread(
            target=server.serve_forever,
            name="observability-metrics-server",
            daemon=True,
        )
        thread.start()
        logger.info("Worker 指标与健康端点已启动：http://%s:%s/metrics", host, port)
        return server
    except Exception:  # noqa: BLE001 - 观测服务不得阻断 Worker 启动
        logger.warning(
            "Worker 指标服务启动失败（端口 %s:%s），业务继续运行。", host, port,
            exc_info=True,
        )
        return None


def stop_metrics_server(server: ThreadingHTTPServer | None) -> None:
    if server is None:
        return
    try:
        server.shutdown()
        server.server_close()
    except Exception:  # noqa: BLE001 - 关闭失败不影响退出
        pass
