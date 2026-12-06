"""第十三章：Embedding Provider 单元测试与真实 Ark Smoke Test。

真实 Smoke Test 默认跳过，避免 CI 依赖外部网络与密钥；
本地验收时用 RUN_ARK_SMOKE=1 运行，确认真实 Endpoint 的维度与批量能力。
"""

import asyncio
import math
import os
from pathlib import Path

import pytest
from dotenv import dotenv_values

from app.core.config import settings
from app.knowledge.embedding import (
    ArkEmbeddingProvider,
    EmbeddingConfigurationError,
    EmbeddingResponseError,
    FakeEmbeddingProvider,
    _is_transient,
    _validate_vectors,
)


def test_validate_vectors_rejects_wrong_dimension_and_nan():
    """数量、维度与 NaN 必须在写库前被发现。"""

    with pytest.raises(EmbeddingResponseError):
        _validate_vectors([[0.1, 0.2]], 2, 2)
    with pytest.raises(EmbeddingResponseError):
        _validate_vectors([[0.1, 0.2]], 1, 3)
    with pytest.raises(EmbeddingResponseError):
        _validate_vectors([[0.1, math.nan]], 1, 2)


def test_ark_provider_requires_configuration():
    """缺少 Key/Endpoint 时显式失败，绝不回退 Fake。"""

    with pytest.raises(EmbeddingConfigurationError):
        ArkEmbeddingProvider(
            api_key="",
            endpoint_id="ep-test",
            model="m",
            dimension=8,
            base_url="http://localhost",
            timeout_seconds=1,
            max_retries=0,
            concurrency=1,
        )
    with pytest.raises(EmbeddingConfigurationError):
        ArkEmbeddingProvider(
            api_key="key",
            endpoint_id="",
            model="m",
            dimension=8,
            base_url="http://localhost",
            timeout_seconds=1,
            max_retries=0,
            concurrency=1,
        )


def test_transient_classification():
    """超时可重试；普通参数错误不可重试。"""

    assert _is_transient(asyncio.TimeoutError()) is True
    assert _is_transient(ValueError("bad")) is False


async def test_fake_provider_is_deterministic_and_dimensioned():
    """Fake Provider 输出稳定维度向量，便于可重复测试。"""

    provider = FakeEmbeddingProvider(dimension=16)
    first = await provider.embed_query("退款政策")
    second = await provider.embed_query("退款政策")
    assert first == second
    assert len(first) == 16
    vectors = await provider.embed_documents(["a", "b"])
    assert len(vectors) == 2
    assert all(len(vector) == 16 for vector in vectors)


def _real_ark_config() -> dict | None:
    """从仓库根目录 .env 读取真实 Ark 配置。"""

    env_path = Path(__file__).resolve().parents[2] / ".env"
    values = dotenv_values(env_path)
    if not values.get("ARK_API_KEY") or not values.get("ARK_EMBEDDING_ENDPOINT_ID"):
        return None
    return {
        "api_key": values["ARK_API_KEY"],
        "endpoint_id": values["ARK_EMBEDDING_ENDPOINT_ID"],
    }


@pytest.mark.skipif(
    os.getenv("RUN_ARK_SMOKE") != "1",
    reason="真实 Ark Smoke Test 需显式设置 RUN_ARK_SMOKE=1",
)
async def test_real_ark_embedding_dimension_and_batch():
    """真实 Endpoint 验收：维度与批量返回数量必须与配置一致。"""

    config = _real_ark_config()
    if config is None:
        pytest.skip("缺少 ARK_API_KEY / ARK_EMBEDDING_ENDPOINT_ID")

    provider = ArkEmbeddingProvider(
        api_key=config["api_key"],
        endpoint_id=config["endpoint_id"],
        model=settings.ARK_EMBEDDING_MODEL,
        dimension=settings.ARK_EMBEDDING_DIMENSION,
        base_url=settings.ARK_EMBEDDING_BASE_URL,
        timeout_seconds=settings.ARK_EMBEDDING_TIMEOUT_SECONDS,
        max_retries=1,
        concurrency=2,
    )
    try:
        query_vector = await provider.embed_query("退款政策：签收后 7 天内支持无理由退货。")
        assert len(query_vector) == settings.ARK_EMBEDDING_DIMENSION
        vectors = await provider.embed_documents(
            ["退款政策说明。", "换货政策说明。"]
        )
        assert len(vectors) == 2
        assert all(len(vector) == settings.ARK_EMBEDDING_DIMENSION for vector in vectors)
    finally:
        await provider.aclose()
