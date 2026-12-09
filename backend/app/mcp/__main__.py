"""独立 MCP 物流服务的进程入口。

用法：

    cd backend
    .venv/bin/python -m app.mcp

必须配置 ``MCP_INTERNAL_TOKEN_SECRET``（至少 32 字符），否则拒绝启动。
"""

import logging

import uvicorn

from app.core.config import settings
from app.mcp.server import create_app
from app.mcp.tokens import MIN_SECRET_LENGTH


def main() -> None:
    secret = settings.MCP_INTERNAL_TOKEN_SECRET
    if not secret or len(secret) < MIN_SECRET_LENGTH:
        raise SystemExit(
            "MCP Server 拒绝启动：请配置至少 "
            f"{MIN_SECRET_LENGTH} 字符的 MCP_INTERNAL_TOKEN_SECRET。"
        )

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    uvicorn.run(
        create_app(),
        host=settings.MCP_LOGISTICS_HOST,
        port=settings.MCP_LOGISTICS_PORT,
        log_level="info",
    )


if __name__ == "__main__":
    main()
