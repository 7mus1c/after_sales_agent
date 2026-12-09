"""LangSmith 追踪配置。

Pydantic Settings 只把 .env 读进配置对象，不会自动写入进程环境变量；
LangChain / LangGraph 读取的是 ``LANGSMITH_*`` 环境变量。因此 API、Worker
与评测入口在启动时显式导出一次。

同时安装带白名单脱敏的 LangSmith Client：SDK 在真正发送 HTTP 请求之前调用
``anonymizer``，保证根 Run、子 Agent、模型与工具所有节点使用同一套策略。
未配置 API Key 时保持关闭并记录告警，绝不把未脱敏数据发往外部服务。
"""

from __future__ import annotations

import logging
import os

import langsmith as ls

from app.core.config import settings
from app.core.trace_privacy import (
    TASK_ID_HMAC_ENV,
    PrivacyClient,
    sanitize_trace_payload,
)

logger = logging.getLogger(__name__)


def _install_redacting_client() -> None:
    """安装全局脱敏 Client；LangChain/LangGraph 通过 get_cached_client 复用它。"""

    client = PrivacyClient(
        api_key=settings.LANGSMITH_API_KEY,
        api_url=settings.LANGSMITH_ENDPOINT or None,
        anonymizer=sanitize_trace_payload,
    )
    ls.configure(
        client=client,
        enabled=True,
        project_name=settings.LANGSMITH_PROJECT,
    )
    logger.info("LangSmith 追踪已启用（已安装脱敏 Client）")


def configure_langsmith_tracing() -> bool:
    """按配置导出 LangSmith 环境变量，返回是否真正启用。"""

    if not settings.LANGSMITH_TRACING:
        os.environ["LANGSMITH_TRACING"] = "false"
        # 清空可能存在的全局 Client，避免热重载后继续上传。
        ls.configure(client=None, enabled=False)
        return False

    if not settings.LANGSMITH_API_KEY:
        logger.warning("LANGSMITH_TRACING 已开启但缺少 LANGSMITH_API_KEY，追踪保持关闭。")
        os.environ["LANGSMITH_TRACING"] = "false"
        ls.configure(client=None, enabled=False)
        return False

    os.environ["LANGSMITH_API_KEY"] = settings.LANGSMITH_API_KEY
    os.environ["LANGSMITH_PROJECT"] = settings.LANGSMITH_PROJECT
    if settings.LANGSMITH_ENDPOINT:
        os.environ["LANGSMITH_ENDPOINT"] = settings.LANGSMITH_ENDPOINT
    if settings.LANGSMITH_TASK_ID_HMAC_KEY:
        os.environ[TASK_ID_HMAC_ENV] = settings.LANGSMITH_TASK_ID_HMAC_KEY
    else:
        logger.warning(
            "LANGSMITH_TASK_ID_HMAC_KEY 未配置：Trace 中的 task_id 将被丢弃，不会降级为普通哈希。"
        )

    try:
        _install_redacting_client()
    except Exception:  # noqa: BLE001 - 追踪失败不得阻断业务启动
        logger.exception("安装 LangSmith 脱敏 Client 失败，追踪保持关闭。")
        os.environ["LANGSMITH_TRACING"] = "false"
        return False

    os.environ["LANGSMITH_TRACING"] = "true"
    return True
