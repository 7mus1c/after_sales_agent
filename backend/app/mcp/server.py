"""独立 MCP Server：只读订单物流查询（MCP Streamable HTTP）。

职责边界（不复制业务规则）：
1. 协议适配（FastMCP / Streamable HTTP）；
2. 参数 Schema 校验（只允许 order_id）；
3. 身份验证（服务间短期签名令牌）与数据库状态复核；
4. 权限验证（order:read）；
5. 调用现有 ``order_service.query_logistics`` Business Service；
6. 把结果转换为 MCP 响应；
7. 安全异常处理：不泄漏密钥、SQL、供应商报文与堆栈。

身份只能来自经过验证的令牌。工具参数中即使出现 tenant_id / user_id /
permission / execution_token，也不会被读取或改变真实身份。
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from mcp.server.fastmcp import FastMCP
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.adapters.logistics import LogisticsUnavailable
from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.mcp.errors import MCPPermissionError, MCPTokenError
from app.mcp.tokens import (
    LOGISTICS_READ_PERMISSION,
    MCPTokenClaims,
    decode_internal_token,
)
from app.services import order_service
from app.services.permission_service import get_user_permissions
from app.services.user_service import get_active_user

logger = logging.getLogger(__name__)

SERVER_NAME = "after-sales-logistics-mcp"
TOOL_NAME = "get_order_logistics"

# 物流事件最多展示条数：避免供应商返回超长轨迹。
MAX_EVENTS = 20
MAX_TEXT_LENGTH = 200


@dataclass(frozen=True)
class VerifiedIdentity:
    """服务端从令牌与数据库共同确认的可信身份。"""

    tenant_id: UUID
    user_id: UUID
    run_id: UUID
    attempt: int
    scope: str
    token_id: str


_identity: ContextVar[VerifiedIdentity | None] = ContextVar(
    "mcp_verified_identity", default=None
)


def current_identity() -> VerifiedIdentity | None:
    return _identity.get()


async def resolve_identity(db, claims: MCPTokenClaims) -> VerifiedIdentity:
    """在数据库边界复核用户、租户与业务权限。

    令牌签名正确不代表用户仍然有效：必须重新检查用户/租户是否启用，
    以及用户是否仍具备 order:read。任一检查失败都拒绝请求。
    """

    user = await get_active_user(db, claims.user_id, claims.tenant_id)
    if user is None:
        # 用户不存在、已停用、租户停用或与令牌租户不一致，统一按身份无效处理。
        raise MCPTokenError("identity_invalid", "令牌身份与有效用户不匹配")

    permissions = await get_user_permissions(
        db, claims.user_id, claims.tenant_id
    )
    if LOGISTICS_READ_PERMISSION not in permissions:
        raise MCPPermissionError("用户缺少 order:read 权限")

    return VerifiedIdentity(
        tenant_id=claims.tenant_id,
        user_id=claims.user_id,
        run_id=claims.run_id,
        attempt=claims.attempt,
        scope=claims.scope,
        token_id=claims.token_id,
    )


def _sanitize_text(value: Any, *, limit: int = MAX_TEXT_LENGTH) -> str:
    """把供应商返回的文本限制为安全字符串（去控制字符、截断）。"""

    if not isinstance(value, str):
        return ""
    cleaned = "".join(
        char for char in value if char.isprintable() or char in "\n\t"
    )
    return cleaned.strip()[:limit]


def _sanitize_events(events: Any) -> list[dict]:
    """只保留标准化的时间与状态字段，限制条数与长度。"""

    if not isinstance(events, list):
        return []
    sanitized: list[dict] = []
    for item in events[:MAX_EVENTS]:
        if not isinstance(item, dict):
            continue
        sanitized.append(
            {
                "at": _sanitize_text(item.get("at"), limit=64),
                "status": _sanitize_text(item.get("status"), limit=64),
            }
        )
    return sanitized


def _error_payload(error_type: str, message: str) -> dict:
    return {
        "success": False,
        "error_type": error_type,
        "error": message,
        "source": {"server": SERVER_NAME, "tool": TOOL_NAME},
    }


mcp = FastMCP(
    SERVER_NAME,
    instructions="只读订单物流查询服务：身份与权限由服务端令牌与数据库校验。",
    stateless_http=True,
    streamable_http_path=settings.MCP_LOGISTICS_PATH,
)


@mcp.tool(name=TOOL_NAME)
async def get_order_logistics(order_id: str) -> dict:
    """查询指定订单的标准物流状态与轨迹（只读）。

    参数只允许 order_id。tenant_id / user_id / 权限等信息一律来自
    经过验证的服务间令牌，不受模型参数影响。
    """

    identity = current_identity()
    if identity is None:
        # 未经过认证中间件的调用必须 fail closed，不能退化成本地查询。
        return _error_payload("unauthorized", "缺少可信身份，本次查询被拒绝。")

    try:
        parsed_order_id = UUID(str(order_id))
    except (TypeError, ValueError):
        return _error_payload("invalid_argument", "order_id 必须是合法 UUID。")

    try:
        async with AsyncSessionLocal() as db:
            info = await order_service.query_logistics(
                db,
                tenant_id=identity.tenant_id,
                user_id=identity.user_id,
                order_id=parsed_order_id,
            )
    except PermissionError:
        # 同租户但非本人订单。
        return _error_payload("permission_denied", "你没有权限执行此工单操作。")
    except ValueError:
        # 跨租户或不存在统一返回「订单不存在」，不泄漏其他租户数据是否存在。
        return _error_payload("business_error", "订单不存在")
    except LogisticsUnavailable:
        return _error_payload(
            "provider_unavailable", "物流供应商暂时不可用，请稍后重试"
        )
    except Exception:  # noqa: BLE001 - 服务端异常只记录日志，不返回内部细节
        logger.exception("MCP 物流查询失败：order_id=%s", parsed_order_id)
        return _error_payload("internal_error", "物流服务执行查询失败。")

    return {
        "success": True,
        "source": {
            "server": SERVER_NAME,
            "tool": TOOL_NAME,
            "order_id": str(parsed_order_id),
            "queried_at": datetime.now(timezone.utc).isoformat(),
        },
        "logistics": {
            "order_id": str(parsed_order_id),
            "order_no": _sanitize_text(info.order_no, limit=64),
            "carrier": _sanitize_text(info.carrier, limit=64),
            "tracking_no": _sanitize_text(info.tracking_no, limit=128) or None,
            "status": str(info.status),
            "raw_status": _sanitize_text(info.raw_status, limit=64) or None,
            "status_recognized": bool(info.status_recognized),
            "events": _sanitize_events(info.events),
        },
    }


class MCPAuthMiddleware(BaseHTTPMiddleware):
    """在 MCP 协议处理前完成服务间身份认证与授权。

    每个 HTTP 请求都带自己的 Bearer Token；令牌失效、用户停用或权限不足
    都会在进入工具前被拒绝，工具层拿不到未经认证的请求。
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        if request.url.path == "/health":
            return await call_next(request)

        header = request.headers.get("authorization") or ""
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return JSONResponse(
                {"error": "unauthorized", "error_type": "token_missing"},
                status_code=401,
            )

        try:
            claims = decode_internal_token(token.strip())
        except MCPTokenError as exc:
            # 区分过期与无效，便于客户端决定是否重新签发；
            # 不返回签名、密钥或声明内容。
            return JSONResponse(
                {"error": "unauthorized", "error_type": exc.error_type},
                status_code=401,
            )
        except Exception:  # noqa: BLE001 - 配置缺失等异常统一按未授权拒绝
            logger.exception("MCP 内部令牌校验异常")
            return JSONResponse(
                {"error": "unauthorized", "error_type": "token_invalid"},
                status_code=401,
            )

        try:
            async with AsyncSessionLocal() as db:
                identity = await resolve_identity(db, claims)
        except MCPPermissionError:
            return JSONResponse(
                {"error": "forbidden", "error_type": "permission_denied"},
                status_code=403,
            )
        except Exception:  # noqa: BLE001 - 身份校验失败一律 401
            logger.exception("MCP 身份数据库校验失败")
            return JSONResponse(
                {"error": "unauthorized", "error_type": "identity_invalid"},
                status_code=401,
            )

        reset_token = _identity.set(identity)
        try:
            return await call_next(request)
        finally:
            _identity.reset(reset_token)


async def _health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": SERVER_NAME})


def create_app():
    """构建可直接由 uvicorn 加载的 ASGI 应用。"""

    app = mcp.streamable_http_app()
    app.add_route("/health", _health, methods=["GET"])
    app.add_middleware(MCPAuthMiddleware)
    return app
