"""8.18 MCP 认证、授权与 Server 工具安全测试。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from app.adapters.logistics import LogisticsUnavailable
from app.core.config import settings
from app.mcp import server as mcp_server
from app.mcp.errors import (
    MCPConfigurationError,
    MCPPermissionError,
    MCPTokenError,
)
from app.mcp.server import VerifiedIdentity, resolve_identity
from app.mcp.tokens import (
    LOGISTICS_READ_SCOPE,
    decode_internal_token,
    issue_internal_token,
)
from app.models.user import User
from app.services import order_service
from tests.fixtures.auth import create_test_user
from tests.fixtures.database import TestSessionLocal

SECRET = "unit-test-mcp-secret-" + "x" * 32


@pytest.fixture
def mcp_secret(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(settings, "MCP_INTERNAL_TOKEN_SECRET", SECRET)
    return SECRET


@pytest.fixture(autouse=True)
def use_test_session_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Server 默认使用生产 Session 工厂；测试切到 NullPool 的测试库。"""

    monkeypatch.setattr(mcp_server, "AsyncSessionLocal", TestSessionLocal)


async def _order(tenant_id, user_id) -> uuid.UUID:
    async with TestSessionLocal() as db:
        order = await order_service.create_order(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            order_no=f"SO-MCP-{uuid.uuid4().hex[:8]}",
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


# ---------------------------------------------------------------------------
# 令牌
# ---------------------------------------------------------------------------


def test_internal_token_roundtrip(mcp_secret: str) -> None:
    tenant_id, user_id, run_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    token = issue_internal_token(
        user_id=user_id, tenant_id=tenant_id, run_id=run_id, attempt=2
    )
    claims = decode_internal_token(token)
    assert claims.user_id == user_id
    assert claims.tenant_id == tenant_id
    assert claims.run_id == run_id
    assert claims.attempt == 2
    assert claims.scope == LOGISTICS_READ_SCOPE
    assert claims.token_id


def test_expired_token_is_rejected(mcp_secret: str) -> None:
    token = issue_internal_token(
        user_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        attempt=0,
        ttl_seconds=1,
        now=datetime.now(timezone.utc) - timedelta(seconds=10),
    )
    with pytest.raises(MCPTokenError) as exc_info:
        decode_internal_token(token)
    assert exc_info.value.error_type == "token_expired"


def test_tampered_token_is_rejected(mcp_secret: str) -> None:
    user_id = uuid.uuid4()
    token = issue_internal_token(
        user_id=user_id, tenant_id=uuid.uuid4(), run_id=uuid.uuid4(), attempt=0
    )
    header, payload, signature = token.split(".")
    forged_payload = jwt.decode(
        token, options={"verify_signature": False}, algorithms=["HS256"]
    )
    forged_payload["tenant_id"] = str(uuid.uuid4())
    forged = jwt.encode(forged_payload, "another-secret-" + "y" * 32, algorithm="HS256")
    with pytest.raises(MCPTokenError) as exc_info:
        decode_internal_token(forged)
    assert exc_info.value.error_type == "token_invalid"


def test_wrong_audience_is_rejected(
    mcp_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = issue_internal_token(
        user_id=uuid.uuid4(), tenant_id=uuid.uuid4(), run_id=uuid.uuid4(), attempt=0
    )
    monkeypatch.setattr(settings, "MCP_INTERNAL_TOKEN_AUDIENCE", "other-service")
    with pytest.raises(MCPTokenError):
        decode_internal_token(token)


def test_wrong_scope_is_rejected(mcp_secret: str) -> None:
    token = issue_internal_token(
        user_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        attempt=0,
        scope="refund:write",
    )
    with pytest.raises(MCPTokenError) as exc_info:
        decode_internal_token(token)
    assert exc_info.value.error_type == "scope_invalid"


def test_missing_or_short_secret_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "MCP_INTERNAL_TOKEN_SECRET", None)
    with pytest.raises(MCPConfigurationError):
        issue_internal_token(
            user_id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            attempt=0,
        )

    monkeypatch.setattr(settings, "MCP_INTERNAL_TOKEN_SECRET", "short")
    with pytest.raises(MCPConfigurationError):
        decode_internal_token("whatever")


# ---------------------------------------------------------------------------
# 数据库身份复核
# ---------------------------------------------------------------------------


async def _claims(test_user, **overrides):
    from app.mcp.tokens import MCPTokenClaims

    values = {
        "issuer": settings.MCP_INTERNAL_TOKEN_ISSUER,
        "audience": settings.MCP_INTERNAL_TOKEN_AUDIENCE,
        "user_id": test_user["id"],
        "tenant_id": test_user["tenant_id"],
        "scope": LOGISTICS_READ_SCOPE,
        "run_id": uuid.uuid4(),
        "attempt": 0,
        "token_id": uuid.uuid4().hex,
        "expires_at": datetime.now(timezone.utc) + timedelta(seconds=60),
    }
    values.update(overrides)
    return MCPTokenClaims(**values)


async def test_resolve_identity_accepts_active_user(test_user) -> None:
    async with TestSessionLocal() as db:
        identity = await resolve_identity(db, await _claims(test_user))
    assert identity.user_id == test_user["id"]
    assert identity.tenant_id == test_user["tenant_id"]


async def test_resolve_identity_rejects_tenant_mismatch(test_user) -> None:
    async with TestSessionLocal() as db:
        with pytest.raises(MCPTokenError):
            await resolve_identity(
                db, await _claims(test_user, tenant_id=uuid.uuid4())
            )


async def test_resolve_identity_rejects_inactive_user(test_user) -> None:
    async with TestSessionLocal() as db:
        await db.execute(
            update(User)
            .where(User.id == test_user["id"])
            .values(is_active=False)
        )
        await db.commit()

    async with TestSessionLocal() as db:
        with pytest.raises(MCPTokenError):
            await resolve_identity(db, await _claims(test_user))

    async with TestSessionLocal() as db:
        await db.execute(
            update(User).where(User.id == test_user["id"]).values(is_active=True)
        )
        await db.commit()


async def test_resolve_identity_requires_order_read_permission(
    test_tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 创建一个没有任何角色权限的用户，验证权限检查是真实执行的。
    async with TestSessionLocal() as db:
        from app.models.role import Role

        role = Role(tenant_id=test_tenant["id"], name="无权限", code="none")
        db.add(role)
        await db.commit()
        role_id = role.id

    user = await create_test_user(
        tenant_id=test_tenant["id"],
        tenant_code=test_tenant["code"],
        role_id=role_id,
        username=f"no_perm_{uuid.uuid4().hex[:8]}",
        email=f"no_perm_{uuid.uuid4().hex[:8]}@example.com",
    )
    async with TestSessionLocal() as db:
        with pytest.raises(MCPPermissionError):
            await resolve_identity(db, await _claims(user))


# ---------------------------------------------------------------------------
# 认证中间件
# ---------------------------------------------------------------------------


async def test_health_endpoint_is_public() -> None:
    app = mcp_server.create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["service"]


async def test_mcp_endpoint_rejects_missing_token(mcp_secret: str) -> None:
    app = mcp_server.create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/mcp", json={})
    assert response.status_code == 401
    assert response.json()["error_type"] == "token_missing"


async def test_mcp_endpoint_rejects_invalid_token(mcp_secret: str) -> None:
    app = mcp_server.create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/mcp",
            json={},
            headers={"Authorization": "Bearer not-a-token"},
        )
    assert response.status_code == 401
    assert response.json()["error_type"] == "token_invalid"


# ---------------------------------------------------------------------------
# Server 工具：身份只来自令牌
# ---------------------------------------------------------------------------


async def test_server_tool_without_identity_fails_closed(mcp_secret: str) -> None:
    payload = await mcp_server.get_order_logistics(str(uuid.uuid4()))
    assert payload["success"] is False
    assert payload["error_type"] == "unauthorized"


async def test_server_tool_rejects_invalid_uuid(mcp_secret: str) -> None:
    mcp_server._identity.set(
        VerifiedIdentity(
            tenant_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            attempt=0,
            scope=LOGISTICS_READ_SCOPE,
            token_id="t",
        )
    )
    try:
        payload = await mcp_server.get_order_logistics("not-a-uuid")
    finally:
        mcp_server._identity.set(None)
    assert payload["success"] is False
    assert payload["error_type"] == "invalid_argument"


async def test_server_tool_cannot_read_cross_tenant_order(
    test_user, mcp_secret: str
) -> None:
    order_id = await _order(test_user["tenant_id"], test_user["id"])
    mcp_server._identity.set(
        VerifiedIdentity(
            tenant_id=uuid.uuid4(),
            user_id=test_user["id"],
            run_id=uuid.uuid4(),
            attempt=0,
            scope=LOGISTICS_READ_SCOPE,
            token_id="t",
        )
    )
    try:
        payload = await mcp_server.get_order_logistics(str(order_id))
    finally:
        mcp_server._identity.set(None)
    assert payload["success"] is False
    assert payload["error_type"] == "business_error"


async def test_server_tool_rejects_other_users_order(
    test_tenant, test_user, mcp_secret: str
) -> None:
    order_id = await _order(test_user["tenant_id"], test_user["id"])
    other = await create_test_user(
        tenant_id=test_tenant["id"],
        tenant_code=test_tenant["code"],
        role_id=test_tenant["customer_role_id"],
        username=f"other_{uuid.uuid4().hex[:8]}",
        email=f"other_{uuid.uuid4().hex[:8]}@example.com",
    )
    mcp_server._identity.set(
        VerifiedIdentity(
            tenant_id=test_user["tenant_id"],
            user_id=other["id"],
            run_id=uuid.uuid4(),
            attempt=0,
            scope=LOGISTICS_READ_SCOPE,
            token_id="t",
        )
    )
    try:
        payload = await mcp_server.get_order_logistics(str(order_id))
    finally:
        mcp_server._identity.set(None)
    assert payload["success"] is False
    assert payload["error_type"] == "permission_denied"


async def test_server_tool_reports_provider_unavailable(
    test_user, mcp_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    order_id = await _order(test_user["tenant_id"], test_user["id"])

    async def raise_unavailable(*args, **kwargs):
        raise LogisticsUnavailable()

    monkeypatch.setattr(
        mcp_server.order_service, "query_logistics", raise_unavailable
    )
    mcp_server._identity.set(
        VerifiedIdentity(
            tenant_id=test_user["tenant_id"],
            user_id=test_user["id"],
            run_id=uuid.uuid4(),
            attempt=0,
            scope=LOGISTICS_READ_SCOPE,
            token_id="t",
        )
    )
    try:
        payload = await mcp_server.get_order_logistics(str(order_id))
    finally:
        mcp_server._identity.set(None)
    assert payload["success"] is False
    assert payload["error_type"] == "provider_unavailable"


async def test_server_tool_signature_only_accepts_order_id(
    mcp_secret: str,
) -> None:
    with pytest.raises(TypeError):
        await mcp_server.get_order_logistics(  # type: ignore[call-arg]
            order_id=str(uuid.uuid4()),
            tenant_id=str(uuid.uuid4()),
        )


def test_server_registers_only_readonly_logistics_tool() -> None:
    import asyncio

    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert [tool.name for tool in tools] == ["get_order_logistics"]
    assert not any("refund" in tool.name or "exchange" in tool.name for tool in tools)
