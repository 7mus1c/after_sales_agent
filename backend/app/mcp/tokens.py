"""MCP 服务间身份令牌的签发与校验。

安全边界：
- 使用独立于用户 JWT 的 ``MCP_INTERNAL_TOKEN_SECRET``；
- 令牌短期有效，只覆盖一次只读查询；
- 至少包含 iss / aud / sub / tenant_id / scope / run_id / attempt / exp；
- 服务端只信任经过签名、issuer、audience、过期时间与数据库状态校验的身份，
  绝不读取工具参数里的 tenant_id / user_id / permission。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import jwt

from app.core.config import settings
from app.mcp.errors import MCPConfigurationError, MCPTokenError

# 只读物流查询的令牌 scope 与对应业务权限码。
LOGISTICS_READ_SCOPE = "logistics:read"
LOGISTICS_READ_PERMISSION = "order:read"

# 密钥最小长度：过短的共享密钥无法提供有意义的签名强度。
MIN_SECRET_LENGTH = 32

_ALGORITHM = "HS256"
_REQUIRED_CLAIMS = (
    "iss",
    "aud",
    "sub",
    "tenant_id",
    "scope",
    "run_id",
    "attempt",
    "iat",
    "exp",
    "jti",
)


@dataclass(frozen=True)
class MCPTokenClaims:
    """经过签名与声明校验的内部令牌身份。"""

    issuer: str
    audience: str
    user_id: UUID
    tenant_id: UUID
    scope: str
    run_id: UUID
    attempt: int
    token_id: str
    expires_at: datetime


def _secret() -> str:
    """读取并校验内部令牌密钥；缺失或过短时 fail closed。"""

    secret = settings.MCP_INTERNAL_TOKEN_SECRET
    if not secret:
        raise MCPConfigurationError("未配置 MCP_INTERNAL_TOKEN_SECRET")
    if len(secret) < MIN_SECRET_LENGTH:
        raise MCPConfigurationError("MCP_INTERNAL_TOKEN_SECRET 长度不足")
    return secret


def issue_internal_token(
    *,
    user_id: UUID,
    tenant_id: UUID,
    run_id: UUID,
    attempt: int,
    scope: str = LOGISTICS_READ_SCOPE,
    ttl_seconds: int | None = None,
    now: datetime | None = None,
) -> str:
    """签发一次短期内部访问令牌。

    run_id 对同步聊天可以是本次调用生成的临时 UUID：令牌仍然一次一签、
    不复用其他用户、租户或 Run 的身份。
    """

    if attempt < 0:
        raise ValueError("attempt 必须是非负整数")
    issued_at = now or datetime.now(timezone.utc)
    ttl = settings.MCP_INTERNAL_TOKEN_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    if ttl <= 0:
        raise ValueError("ttl_seconds 必须大于 0")
    payload = {
        "iss": settings.MCP_INTERNAL_TOKEN_ISSUER,
        "aud": settings.MCP_INTERNAL_TOKEN_AUDIENCE,
        "sub": str(user_id),
        "tenant_id": str(tenant_id),
        "scope": scope,
        "run_id": str(run_id),
        "attempt": attempt,
        "iat": issued_at,
        "exp": issued_at + timedelta(seconds=ttl),
        "jti": uuid4().hex,
    }
    return jwt.encode(payload, _secret(), algorithm=_ALGORITHM)


def decode_internal_token(token: str) -> MCPTokenClaims:
    """校验签名、issuer、audience、有效期与声明结构。

    任何失败都转换为 MCPTokenError（服务端映射为 401），不向调用方
    暴露 PyJWT 的原始异常细节。
    """

    if not token:
        raise MCPTokenError("token_missing", "缺少内部访问令牌")

    try:
        payload = jwt.decode(
            token,
            _secret(),
            algorithms=[_ALGORITHM],
            audience=settings.MCP_INTERNAL_TOKEN_AUDIENCE,
            issuer=settings.MCP_INTERNAL_TOKEN_ISSUER,
            options={"require": list(_REQUIRED_CLAIMS)},
        )
    except jwt.ExpiredSignatureError as exc:
        raise MCPTokenError("token_expired", "内部访问令牌已过期") from exc
    except jwt.InvalidTokenError as exc:
        # 覆盖签名错误、audience/issuer 不匹配、缺少声明与格式错误。
        raise MCPTokenError("token_invalid", "内部访问令牌无效") from exc

    scope = payload.get("scope")
    if scope != LOGISTICS_READ_SCOPE:
        raise MCPTokenError("scope_invalid", "内部访问令牌 scope 不合法")

    try:
        user_id = UUID(str(payload["sub"]))
        tenant_id = UUID(str(payload["tenant_id"]))
        run_id = UUID(str(payload["run_id"]))
        attempt = int(payload["attempt"])
    except (TypeError, ValueError, KeyError) as exc:
        raise MCPTokenError("claims_invalid", "内部访问令牌声明不合法") from exc
    if attempt < 0:
        raise MCPTokenError("claims_invalid", "内部访问令牌 attempt 不合法")

    token_id = payload.get("jti")
    if not isinstance(token_id, str) or not token_id:
        raise MCPTokenError("claims_invalid", "内部访问令牌缺少 jti")

    return MCPTokenClaims(
        issuer=str(payload["iss"]),
        audience=str(payload["aud"]),
        user_id=user_id,
        tenant_id=tenant_id,
        scope=scope,
        run_id=run_id,
        attempt=attempt,
        token_id=token_id,
        expires_at=datetime.fromtimestamp(float(payload["exp"]), tz=timezone.utc),
    )
