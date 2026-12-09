"""8.18 MCP Client 真实协议调用、故障处理与独立进程集成测试。"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.agents.ticket_agent.context.runtime import TicketAgentContext
from app.core.config import settings
from app.mcp import client as mcp_client
from app.mcp import logistics_tool
from app.mcp.errors import (
    MCPAuthError,
    MCPInvalidResponse,
    MCPPermissionError,
    MCPTimeout,
    MCPUnavailable,
)
from app.mcp.logistics_tool import TriageEvidenceLedger, build_logistics_mcp_tool
from app.mcp.tokens import issue_internal_token
from app.models.run_event import RunEventType
from app.services import order_service, run_event_service
from tests.fixtures.auth import create_test_user
from tests.fixtures.database import TestSessionLocal

SECRET = "integration-mcp-secret-" + "z" * 32


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _create_order(tenant_id, user_id) -> uuid.UUID:
    async with TestSessionLocal() as db:
        order = await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no=f"SO-MCP-IT-{uuid.uuid4().hex[:8]}",
            items=[
                {
                    "product_id": "p-1",
                    "sku": "SKU-1",
                    "name": "耳机",
                    "quantity": 1,
                    "unit_price": Decimal("100.00"),
                }
            ],
        )
        return order.id


def _start_server(port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env.update(
        {
            "DATABASE_URL": settings.TEST_DATABASE_URL,
            "TEST_DATABASE_URL": settings.TEST_DATABASE_URL,
            "MCP_INTERNAL_TOKEN_SECRET": SECRET,
            "MCP_LOGISTICS_PORT": str(port),
            "MCP_LOGISTICS_URL": f"http://127.0.0.1:{port}/mcp",
            "LANGSMITH_TRACING": "false",
        }
    )
    return subprocess.Popen(
        [sys.executable, "-m", "app.mcp"],
        cwd=os.getcwd(),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


async def _wait_health(port: int, timeout: float = 30.0) -> bool:
    import httpx

    deadline = time.monotonic() + timeout
    async with httpx.AsyncClient() as http:
        while time.monotonic() < deadline:
            try:
                response = await http.get(f"http://127.0.0.1:{port}/health")
                if response.status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.3)
    return False


def _stop(proc: subprocess.Popen) -> str:
    proc.terminate()
    try:
        output = proc.communicate(timeout=10)[0]
    except subprocess.TimeoutExpired:
        proc.kill()
        output = proc.communicate()[0]
    return (output or b"").decode(errors="replace")


@pytest.fixture
def mcp_env(monkeypatch: pytest.MonkeyPatch) -> int:
    port = _free_port()
    monkeypatch.setattr(settings, "MCP_INTERNAL_TOKEN_SECRET", SECRET)
    monkeypatch.setattr(settings, "MCP_LOGISTICS_PORT", port)
    monkeypatch.setattr(
        settings, "MCP_LOGISTICS_URL", f"http://127.0.0.1:{port}/mcp"
    )
    monkeypatch.setattr(settings, "MCP_CLIENT_TIMEOUT_SECONDS", 8.0)
    monkeypatch.setattr(settings, "MCP_CLIENT_MAX_RETRIES", 0)
    return port


async def test_mcp_server_process_end_to_end(
    test_tenant, test_user, mcp_env: int
) -> None:
    """独立进程 + 真实 MCP 协议 + 真实数据库的端到端验收。"""

    order_id = await _create_order(test_user["tenant_id"], test_user["id"])
    proc = _start_server(mcp_env)
    try:
        assert await _wait_health(mcp_env), _stop(proc)

        payload = await mcp_client.call_get_order_logistics(
            order_id=order_id,
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
            run_id=uuid.uuid4(),
            attempt=0,
        )
        assert payload["success"] is True
        assert payload["source"]["tool"] == "get_order_logistics"
        assert payload["logistics"]["order_id"] == str(order_id)
        assert payload["logistics"]["status"]

        # 伪造租户：令牌签名有效，但数据库复核发现用户不属于该租户。
        with pytest.raises(MCPAuthError):
            await mcp_client.call_get_order_logistics(
                order_id=order_id,
                tenant_id=uuid.uuid4(),
                user_id=test_user["id"],
                run_id=None,
                attempt=0,
            )

        # 无 order:read 权限的用户：403 → MCPPermissionError。
        async with TestSessionLocal() as db:
            from app.models.role import Role

            role = Role(tenant_id=test_tenant["id"], name="无权限", code="none-it")
            db.add(role)
            await db.commit()
            role_id = role.id
        no_perm = await create_test_user(
            tenant_id=test_tenant["id"],
            tenant_code=test_tenant["code"],
            role_id=role_id,
            username=f"it_noperm_{uuid.uuid4().hex[:8]}",
            email=f"it_noperm_{uuid.uuid4().hex[:8]}@example.com",
        )
        with pytest.raises(MCPPermissionError):
            await mcp_client.call_get_order_logistics(
                order_id=order_id,
                tenant_id=no_perm["tenant_id"],
                user_id=no_perm["id"],
                run_id=None,
                attempt=0,
            )

        # 过期令牌：真实服务端返回 401。
        expired = issue_internal_token(
            user_id=test_user["id"],
            tenant_id=test_user["tenant_id"],
            run_id=uuid.uuid4(),
            attempt=0,
            ttl_seconds=1,
            now=datetime.now(timezone.utc) - timedelta(seconds=30),
        )
        with pytest.raises(Exception):
            await _list_tools_with_token(expired)

        # 服务不可达：不重试、不伪造成功。
        _stop(proc)
        with pytest.raises(MCPUnavailable):
            await mcp_client.call_get_order_logistics(
                order_id=order_id,
                tenant_id=test_user["tenant_id"],
                user_id=test_user["id"],
                run_id=None,
                attempt=0,
            )
    finally:
        if proc.poll() is None:
            _stop(proc)


async def _list_tools_with_token(token: str) -> list:
    import httpx
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(5.0),
    ) as http_client:
        async with streamable_http_client(
            settings.mcp_logistics_url, http_client=http_client
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                return listed.tools


# ---------------------------------------------------------------------------
# Client 解析、超时与重试
# ---------------------------------------------------------------------------


def test_extract_payload_accepts_json_text() -> None:
    payload = mcp_client._extract_payload(
        [
            {
                "type": "text",
                "text": (
                    '{"success": true, "logistics": {"order_id": "1",'
                    ' "order_no": "SO-1", "carrier": "SF", "tracking_no": null,'
                    ' "status": "in_transit", "raw_status": "x",'
                    ' "status_recognized": true, "events": []}}'
                ),
            }
        ]
    )
    assert payload["success"] is True


def test_extract_payload_rejects_invalid_structure() -> None:
    with pytest.raises(MCPInvalidResponse):
        mcp_client._extract_payload("not-json")
    with pytest.raises(MCPInvalidResponse):
        mcp_client._extract_payload('{"success": true}')
    with pytest.raises(MCPInvalidResponse):
        mcp_client._extract_payload('{"success": false}')


async def test_timeout_is_retried_then_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "MCP_INTERNAL_TOKEN_SECRET", SECRET)
    monkeypatch.setattr(settings, "MCP_CLIENT_MAX_RETRIES", 1)
    calls = 0

    async def slow_fetch(**kwargs):
        nonlocal calls
        calls += 1
        raise asyncio.TimeoutError

    monkeypatch.setattr(mcp_client, "_fetch_once", slow_fetch)

    with pytest.raises(MCPTimeout):
        await mcp_client.call_get_order_logistics(
            order_id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            run_id=None,
            attempt=0,
        )
    assert calls == 2


async def test_invalid_response_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "MCP_INTERNAL_TOKEN_SECRET", SECRET)
    monkeypatch.setattr(settings, "MCP_CLIENT_MAX_RETRIES", 2)
    calls = 0

    async def bad_fetch(**kwargs):
        nonlocal calls
        calls += 1
        raise MCPInvalidResponse("bad")

    monkeypatch.setattr(mcp_client, "_fetch_once", bad_fetch)

    with pytest.raises(MCPInvalidResponse):
        await mcp_client.call_get_order_logistics(
            order_id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            run_id=None,
            attempt=0,
        )
    assert calls == 1


# ---------------------------------------------------------------------------
# LangChain 工具：账本与事件
# ---------------------------------------------------------------------------


class _FakeTransaction:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSessionFactory:
    def begin(self):
        return _FakeTransaction()


async def test_logistics_tool_records_events_and_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[dict] = []

    async def fake_record(db, run_id, **kwargs):
        events.append(kwargs)

    async def fake_call(**kwargs):
        return {
            "success": True,
            "source": {"server": "after-sales-logistics-mcp"},
            "logistics": {
                "order_id": str(kwargs["order_id"]),
                "order_no": "SO-1",
                "carrier": "SF",
                "tracking_no": None,
                "status": "delivered",
                "raw_status": "delivered",
                "status_recognized": True,
                "events": [],
            },
        }

    monkeypatch.setattr(logistics_tool, "call_get_order_logistics", fake_call)
    monkeypatch.setattr(run_event_service, "record_logical_event", fake_record)

    ledger = TriageEvidenceLedger()
    context = TicketAgentContext(
        tenant_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        attempt=1,
        session_factory=_FakeSessionFactory(),  # type: ignore[arg-type]
    )
    tool = build_logistics_mcp_tool(context, ledger)
    order_id = uuid.uuid4()

    result = await tool.ainvoke({"order_id": str(order_id)})

    assert result["success"] is True
    assert ledger.get(str(order_id)) is not None
    assert [event["event_type"] for event in events] == [
        RunEventType.TOOL_STARTED,
        RunEventType.TOOL_COMPLETED,
    ]
    assert all(event["tool_name"] == "get_order_logistics" for event in events)
    assert events[1]["success"] is True


async def test_logistics_tool_failure_is_structured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_call(**kwargs):
        raise MCPTimeout("timeout")

    monkeypatch.setattr(logistics_tool, "call_get_order_logistics", fake_call)
    ledger = TriageEvidenceLedger()
    context = TicketAgentContext(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())
    tool = build_logistics_mcp_tool(context, ledger)
    order_id = uuid.uuid4()

    result = await tool.ainvoke({"order_id": str(order_id)})

    assert result["success"] is False
    assert result["error_type"] == "mcp_timeout"
    assert ledger.get(str(order_id)) is None
    assert ledger.failures()[str(order_id)] == "mcp_timeout"
    # 失败结果不能包含异常堆栈或内部细节。
    assert "timeout" not in result["error"].lower()
