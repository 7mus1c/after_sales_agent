"""MCP Client：真实连接独立 MCP Server 并调用只读物流工具。

同时使用：
- 官方 MCP Python SDK 的 Streamable HTTP Client 与 ClientSession；
- langchain-mcp-adapters 把 MCP 工具转换为 LangChain Tool。

生命周期：
- 每次调用独立创建连接、初始化会话、发现工具、调用工具、关闭连接；
- 认证令牌按调用签发，不跨 Run / 用户 / 租户复用。

失败处理：
- 连接失败 / 超时 / 协议错误 / 身份失效 / 权限不足 / 参数错误 / 非法响应
  都有稳定的错误类型；
- 只读工具仅对瞬时错误做有限重试，超时不推断服务端一定未执行；
- 绝不把异常向上伪装成成功结果。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from langchain_mcp_adapters.tools import load_mcp_tools
from mcp import McpError
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.core.config import settings
from app.mcp.errors import (
    MCPAuthError,
    MCPError,
    MCPInvalidArgument,
    MCPInvalidResponse,
    MCPPermissionError,
    MCPProtocolError,
    MCPTimeout,
    MCPToolExecutionError,
    MCPUnavailable,
)
from app.mcp.tokens import issue_internal_token

logger = logging.getLogger(__name__)

SERVER_NAME = "after-sales-logistics-mcp"
TOOL_NAME = "get_order_logistics"

# JSON-RPC 标准错误码：参数错误与未知方法需要区分，便于判断是否可重试。
_JSONRPC_INVALID_PARAMS = -32602
_JSONRPC_METHOD_NOT_FOUND = -32601

# 只读查询允许出现的业务字段，避免把服务端返回的任意结构当成可信结果。
_REQUIRED_LOGISTICS_FIELDS = (
    "order_id",
    "order_no",
    "carrier",
    "tracking_no",
    "status",
    "raw_status",
    "status_recognized",
    "events",
)


def _text_from_content(raw: Any) -> str | None:
    """从 LangChain MCP Adapter 返回的内容块中提取文本。"""

    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        text = raw.get("text")
        return text if isinstance(text, str) else None
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            text = _text_from_content(item)
            if text:
                parts.append(text)
        return "".join(parts) if parts else None
    return None


def _extract_payload(raw: Any) -> dict:
    """解析并校验 MCP 工具返回的结构化 JSON。"""

    if isinstance(raw, dict) and "success" in raw:
        payload = raw
    else:
        text = _text_from_content(raw)
        if text is None:
            raise MCPInvalidResponse("MCP 工具返回内容为空")
        try:
            payload = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise MCPInvalidResponse("MCP 工具返回内容不是合法 JSON") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("success"), bool):
        raise MCPInvalidResponse("MCP 工具返回结构缺少布尔 success")

    if payload["success"]:
        logistics = payload.get("logistics")
        if not isinstance(logistics, dict):
            raise MCPInvalidResponse("MCP 成功结果缺少 logistics")
        missing = [key for key in _REQUIRED_LOGISTICS_FIELDS if key not in logistics]
        if missing:
            raise MCPInvalidResponse(
                f"MCP 物流结果缺少字段：{','.join(missing)}"
            )
    else:
        error_type = payload.get("error_type")
        if not isinstance(error_type, str) or not error_type:
            raise MCPInvalidResponse("MCP 失败结果缺少 error_type")

    return payload


def _raise_for_mcp_error(exc: McpError) -> None:
    code = getattr(getattr(exc, "error", None), "code", None)
    if code == _JSONRPC_INVALID_PARAMS:
        raise MCPInvalidArgument("MCP 参数校验失败") from exc
    if code == _JSONRPC_METHOD_NOT_FOUND:
        raise MCPProtocolError("MCP 工具方法不存在") from exc
    raise MCPToolExecutionError("MCP 工具执行失败") from exc


def _http_status(exc: BaseException) -> int | None:
    """在 ExceptionGroup 中查找 HTTP 状态码。

    Streamable HTTP 客户端会把 401/403 包装成 anyio ExceptionGroup，
    必须展开后才能把认证/权限失败与协议异常区分开。
    """

    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    for sub_exception in getattr(exc, "exceptions", ()) or ():
        status = _http_status(sub_exception)
        if status is not None:
            return status
    return None


def _find_exception(
    exc: BaseException, types: tuple[type[BaseException], ...]
) -> BaseException | None:
    """在 ExceptionGroup 中递归查找指定类型的底层异常。

    传输层异常（连接失败、读超时）同样会被 anyio 的 TaskGroup 包装成
    ExceptionGroup；不展开就会把「服务不可达」误判为协议异常。
    """

    if isinstance(exc, types):
        return exc
    for sub_exception in getattr(exc, "exceptions", ()) or ():
        found = _find_exception(sub_exception, types)
        if found is not None:
            return found
    return None


async def _fetch_once(
    *,
    order_id: UUID,
    token: str,
    timeout_seconds: float,
) -> dict:
    """建立一次 MCP 会话并调用只读物流工具。"""

    read_timeout = timedelta(seconds=timeout_seconds)
    # 新版本 SDK 通过显式 httpx.AsyncClient 传递认证头与超时配置。
    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=True,
    ) as http_client:
        async with streamable_http_client(
            settings.mcp_logistics_url,
            http_client=http_client,
        ) as (read_stream, write_stream, _):
            async with ClientSession(
                read_stream,
                write_stream,
                read_timeout_seconds=read_timeout,
            ) as session:
                await session.initialize()

                # 显式发现工具：既验证服务端确实注册了目标工具，也避免调用未知方法。
                listed = await session.list_tools()
                names = {tool.name for tool in listed.tools}
                if TOOL_NAME not in names:
                    raise MCPInvalidResponse("MCP 服务未提供 get_order_logistics")

                # 通过官方兼容的 LangChain MCP Adapter 调用同一会话中的工具。
                langchain_tools = await load_mcp_tools(session, server_name="logistics")
                tool = next(
                    (item for item in langchain_tools if item.name == TOOL_NAME), None
                )
                if tool is None:
                    raise MCPInvalidResponse("MCP 工具转换失败")

                raw = await tool.ainvoke({"order_id": str(order_id)})
                return _extract_payload(raw)


async def call_get_order_logistics(
    *,
    order_id: UUID,
    tenant_id: UUID,
    user_id: UUID,
    run_id: UUID | None,
    attempt: int | None,
    timeout_seconds: float | None = None,
) -> dict:
    """调用 MCP Server 的只读物流工具。

    身份令牌由调用方身份签发，模型无法提供或覆盖。
    只对瞬时错误做有限重试；鉴权、参数与业务错误不重试。
    """

    timeout = timeout_seconds or settings.MCP_CLIENT_TIMEOUT_SECONDS
    max_attempts = 1 + settings.MCP_CLIENT_MAX_RETRIES
    # 同步聊天没有 Run：生成一次性的 run_id，仍然满足令牌一次一签。
    effective_run_id = run_id or uuid4()
    effective_attempt = 0 if attempt is None else attempt

    last_error: MCPError | None = None
    for index in range(max_attempts):
        token = issue_internal_token(
            user_id=user_id,
            tenant_id=tenant_id,
            run_id=effective_run_id,
            attempt=effective_attempt,
        )
        try:
            return await asyncio.wait_for(
                _fetch_once(
                    order_id=order_id,
                    token=token,
                    timeout_seconds=timeout,
                ),
                timeout=timeout,
            )
        except MCPError as exc:
            last_error = exc
            if not exc.retryable or index == max_attempts - 1:
                raise
            logger.warning(
                "MCP 只读调用瞬时失败，准备重试：error_type=%s attempt=%s",
                exc.error_type,
                index + 1,
            )
            await asyncio.sleep(0.2 * (index + 1))
        except asyncio.TimeoutError as exc:
            last_error = MCPTimeout("MCP 调用超时")
            if index == max_attempts - 1:
                raise last_error from exc
            await asyncio.sleep(0.2 * (index + 1))
        except McpError as exc:
            _raise_for_mcp_error(exc)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last_error = MCPUnavailable("无法连接 MCP Server")
            if index == max_attempts - 1:
                raise last_error from exc
            await asyncio.sleep(0.2 * (index + 1))
        except httpx.TimeoutException as exc:
            last_error = MCPTimeout("MCP HTTP 请求超时")
            if index == max_attempts - 1:
                raise last_error from exc
            await asyncio.sleep(0.2 * (index + 1))
        except (MCPInvalidResponse, MCPInvalidArgument, MCPToolExecutionError):
            # 结果不可信或参数错误：立即失败，不重试、不伪造。
            raise
        except Exception as exc:  # noqa: BLE001 - 连接/协议层异常统一映射
            status = _http_status(exc)
            if status == 401:
                raise MCPAuthError("MCP Server 拒绝内部令牌") from exc
            if status == 403:
                raise MCPPermissionError("MCP Server 拒绝当前权限") from exc
            if status in (502, 503, 504):
                # 网关/代理无法到达 MCP Server，属于服务不可用。
                last_error = MCPUnavailable("MCP Server 暂时不可用")
                if index == max_attempts - 1:
                    raise last_error from exc
                await asyncio.sleep(0.2 * (index + 1))
                continue
            # 连接失败/超时在 CI 上会以 ExceptionGroup 形式出现，
            # 必须展开后按「服务不可用/超时」处理，不能报成协议异常。
            if _find_exception(exc, (httpx.ConnectError,)) is not None:
                last_error = MCPUnavailable("无法连接 MCP Server")
                if index == max_attempts - 1:
                    raise last_error from exc
                await asyncio.sleep(0.2 * (index + 1))
                continue
            if _find_exception(exc, (httpx.TimeoutException,)) is not None:
                last_error = MCPTimeout("MCP HTTP 请求超时")
                if index == max_attempts - 1:
                    raise last_error from exc
                await asyncio.sleep(0.2 * (index + 1))
                continue
            logger.warning(
                "MCP 调用异常：%s", type(exc).__name__, exc_info=False
            )
            raise MCPProtocolError("MCP 协议层异常") from exc

    # 理论上不可达：循环内要么返回，要么抛出。
    raise last_error or MCPProtocolError("MCP 调用失败")
