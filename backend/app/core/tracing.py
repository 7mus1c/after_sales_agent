"""LangSmith 追踪配置。

Pydantic Settings 只把 .env 读进配置对象，不会自动写入进程环境变量；
LangChain / LangGraph 读取的是 ``LANGSMITH_*`` 环境变量。因此 API、Worker
与评测入口在启动时显式导出一次。

未配置 API Key 时保持关闭并记录告警，绝不把未脱敏数据发往外部服务。
"""

from __future__ import annotations

import logging
import os

from app.core.config import settings

logger = logging.getLogger(__name__)


def configure_langsmith_tracing() -> bool:
    """按配置导出 LangSmith 环境变量，返回是否真正启用。"""

    if not settings.LANGSMITH_TRACING:
        os.environ["LANGSMITH_TRACING"] = "false"
        return False

    if not settings.LANGSMITH_API_KEY:
        logger.warning("LANGSMITH_TRACING 已开启但缺少 LANGSMITH_API_KEY，追踪保持关闭。")
        os.environ["LANGSMITH_TRACING"] = "false"
        return False

    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGSMITH_API_KEY"] = settings.LANGSMITH_API_KEY
    os.environ["LANGSMITH_PROJECT"] = settings.LANGSMITH_PROJECT
    if settings.LANGSMITH_ENDPOINT:
        os.environ["LANGSMITH_ENDPOINT"] = settings.LANGSMITH_ENDPOINT
    logger.info("LangSmith 追踪已启用：project=%s", settings.LANGSMITH_PROJECT)
    return True
