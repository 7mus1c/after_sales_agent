"""Embedding Provider 适配层。

生产实现使用火山引擎 Ark 官方 SDK 的多模态 Embedding 接口：

    POST /api/v3/embeddings/multimodal
    model = ARK_EMBEDDING_ENDPOINT_ID（推理接入点 ID）

注意：`doubao-embedding-vision-250615` 不支持新版本才提供的 `instructions`
参数；多模态接口的 `input` 是一个「内容片段列表」，代表一条待嵌入输入，
因此批量文本必须拆成多次请求，由本模块以受控并发执行。

该模块只负责「文本 → 向量」，不接触数据库；维度、模型标识与索引空间的
一致性由调用方（摄取 Worker / 检索服务）写入并过滤。
"""

import asyncio
import hashlib
import logging
import math
from typing import Protocol

from app.core.config import settings

logger = logging.getLogger(__name__)


class EmbeddingError(RuntimeError):
    """Embedding 调用的基类异常。"""


class EmbeddingConfigurationError(EmbeddingError):
    """配置缺失或不合法（例如没有 API Key / Endpoint ID）。"""


class EmbeddingResponseError(EmbeddingError):
    """Provider 返回的结构、数量或向量内容不合法。"""


class EmbeddingTransientError(EmbeddingError):
    """可恢复错误：超时、限流、连接失败、5xx。"""


class EmbeddingPermanentError(EmbeddingError):
    """不可重试错误：认证失败、参数错误、权限不足。"""


class EmbeddingProvider(Protocol):
    """Embedding Provider 的统一接口。"""

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """把多条文本转换为向量，返回顺序与输入一致。"""

    async def embed_query(self, text: str) -> list[float]:
        """把查询文本转换为向量。"""


def _validate_vectors(
    vectors: list[list[float]], expected_count: int, expected_dimension: int
) -> None:
    """校验响应数量、维度以及向量中的非法数值。

    该检查在写入数据库前执行：数量不一致或维度不符时绝不能静默截断，
    否则会把错误向量写入正式索引空间。
    """

    if len(vectors) != expected_count:
        raise EmbeddingResponseError(
            f"Embedding 返回数量不匹配：期望 {expected_count}，实际 {len(vectors)}。"
        )
    for index, vector in enumerate(vectors):
        if not isinstance(vector, (list, tuple)):
            raise EmbeddingResponseError(f"第 {index} 条 Embedding 不是向量。")
        if len(vector) != expected_dimension:
            raise EmbeddingResponseError(
                f"第 {index} 条 Embedding 维度不匹配："
                f"期望 {expected_dimension}，实际 {len(vector)}。"
            )
        for value in vector:
            if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                # NaN/Infinity 会让 pgvector 写入或余弦距离计算产生未定义结果。
                raise EmbeddingResponseError(
                    f"第 {index} 条 Embedding 含有非法数值。"
                )


def _to_float_list(vector) -> list[float]:
    """把 SDK 返回的向量转成普通 float 列表，避免 ORM 写入 numpy 等类型。"""

    return [float(value) for value in vector]


class ArkEmbeddingProvider:
    """Ark 多模态 Embedding 适配器。

    - 使用异步客户端，避免在异步服务中执行阻塞调用；
    - 单条输入一次请求，批量由 `_run_batch` 做受控并发；
    - 对限流/超时/连接类错误做有限重试，认证和参数错误立即失败；
    - 日志不记录 API Key 与完整请求文本。
    """

    def __init__(
        self,
        *,
        api_key: str,
        endpoint_id: str,
        model: str,
        dimension: int,
        base_url: str,
        timeout_seconds: float,
        max_retries: int,
        concurrency: int,
    ) -> None:
        if not api_key:
            raise EmbeddingConfigurationError("缺少 ARK_API_KEY，无法调用 Embedding。")
        if not endpoint_id:
            raise EmbeddingConfigurationError(
                "缺少 ARK_EMBEDDING_ENDPOINT_ID，无法调用 Embedding。"
            )
        if dimension <= 0:
            raise EmbeddingConfigurationError("Embedding 维度必须大于 0。")

        # 延迟导入：只有真正使用 Ark 时才要求安装 SDK，测试可注入 Fake Provider。
        from volcenginesdkarkruntime import AsyncArk

        self.model = model
        self.endpoint_id = endpoint_id
        self.dimension = dimension
        self.max_retries = max_retries
        self._concurrency = max(1, concurrency)
        self._client = AsyncArk(
            api_key=api_key,
            base_url=base_url,
            timeout=timeout_seconds,
        )

    async def aclose(self) -> None:
        """释放 SDK 的 HTTP 连接。"""

        await self._client.close()

    async def _embed_one(self, text: str) -> list[float]:
        """对单条文本执行一次 Embedding，带有限重试。"""

        if not text or not text.strip():
            raise EmbeddingPermanentError("Embedding 输入不能为空。")

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                # 多模态接口的 input 是「一条输入的内容片段列表」。
                response = await self._client.multimodal_embeddings.create(
                    model=self.endpoint_id,
                    input=[{"type": "text", "text": text}],
                )
                data = response.data
                # 单条输入时 SDK 返回对象；兼容未来可能返回列表的情况。
                if isinstance(data, list):
                    if len(data) != 1:
                        raise EmbeddingResponseError(
                            f"单条 Embedding 返回了 {len(data)} 条结果。"
                        )
                    data = data[0]
                vector = _to_float_list(data.embedding)
                _validate_vectors([vector], 1, self.dimension)
                return vector
            except EmbeddingResponseError:
                # 结构/维度错误重试也不会自愈，直接抛出。
                raise
            except Exception as exc:  # noqa: BLE001 - 统一分类后再决定是否重试
                if not _is_transient(exc):
                    raise EmbeddingPermanentError(
                        f"Embedding 调用失败（{type(exc).__name__}）。"
                    ) from exc
                last_error = exc
                if attempt >= self.max_retries:
                    break
                # 指数退避 + 抖动，避免多个 Worker 同时重试打爆限流。
                delay = min(2 ** attempt, 8)
                await asyncio.sleep(delay)

        raise EmbeddingTransientError(
            f"Embedding 调用在重试后仍然失败（{type(last_error).__name__}）。"
        ) from last_error

    async def _run_batch(self, texts: list[str]) -> list[list[float]]:
        """在并发上限内批量执行单条请求，保持输入顺序。"""

        semaphore = asyncio.Semaphore(self._concurrency)

        async def run(text: str) -> list[float]:
            async with semaphore:
                return await self._embed_one(text)

        return list(await asyncio.gather(*(run(text) for text in texts)))

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """批量文本向量化：按批切分后并发请求，再整体校验。"""

        if not texts:
            return []
        batch_size = max(1, settings.KNOWLEDGE_EMBEDDING_BATCH_SIZE)
        vectors: list[list[float]] = []
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            vectors.extend(await self._run_batch(batch))
        _validate_vectors(vectors, len(texts), self.dimension)
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        """查询向量：必须与文档向量使用同一模型/维度。"""

        return await self._embed_one(text)


def _is_transient(exc: Exception) -> bool:
    """判断异常是否属于可恢复错误。

    认证失败、参数错误、权限不足、内容审核等永久性错误不允许重试，
    避免无意义的等待与重复计费。
    """

    from volcenginesdkarkruntime import _exceptions as ark_exceptions

    if isinstance(
        exc,
        (
            ark_exceptions.ArkAPIConnectionError,
            ark_exceptions.ArkAPITimeoutError,
            ark_exceptions.ArkRateLimitError,
            ark_exceptions.ArkInternalServerError,
        ),
    ):
        return True
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    # 其余 HTTP 状态错误按状态码分类：429/5xx 可重试，4xx 不可重试。
    if isinstance(exc, ark_exceptions.ArkAPIStatusError):
        status_code = getattr(exc, "status_code", None)
        return isinstance(status_code, int) and (
            status_code == 429 or status_code >= 500
        )
    return False


class FakeEmbeddingProvider:
    """仅供自动化测试的确定性 Provider。

    生产代码不会回退到该实现；测试用它构造可重复的向量，从而验证
    检索、维度校验与失败处理，而不需要真实调用 Ark。
    """

    def __init__(self, dimension: int = 8) -> None:
        self.dimension = dimension
        # 允许测试注入一次性故障，验证 Worker 的重试与失败恢复。
        self.fail_times = 0

    def _vector(self, text: str) -> list[float]:
        # 用 SHA-256 派生稳定的伪随机向量，并做归一化，便于余弦相似度比较。
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        raw = [(digest[i % len(digest)] / 255.0) * 2 - 1 for i in range(self.dimension)]
        norm = math.sqrt(sum(value * value for value in raw)) or 1.0
        return [value / norm for value in raw]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise EmbeddingTransientError("测试注入的 Embedding 故障。")
        vectors = [self._vector(text) for text in texts]
        _validate_vectors(vectors, len(texts), self.dimension)
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise EmbeddingTransientError("测试注入的 Embedding 故障。")
        vector = self._vector(text)
        _validate_vectors([vector], 1, self.dimension)
        return vector


_provider: EmbeddingProvider | None = None


def get_embedding_provider() -> EmbeddingProvider:
    """返回进程级 Embedding Provider。

    配置缺失时抛出 EmbeddingConfigurationError，绝不静默回退到 Fake。
    """

    global _provider
    if _provider is None:
        # 只有显式配置 fake 时才使用确定性向量（E2E / 预发）；
        # 其他任何取值都必须走 Ark，缺少凭据时由 Ark Provider 显式报错。
        if settings.EMBEDDING_PROVIDER == "fake":
            _provider = FakeEmbeddingProvider(
                dimension=settings.ARK_EMBEDDING_DIMENSION
            )
            return _provider
        if settings.EMBEDDING_PROVIDER != "ark":
            raise EmbeddingConfigurationError(
                "EMBEDDING_PROVIDER 只支持 ark / fake，"
                f"当前为 {settings.EMBEDDING_PROVIDER!r}"
            )
        _provider = ArkEmbeddingProvider(
            api_key=settings.ARK_API_KEY or "",
            endpoint_id=settings.ARK_EMBEDDING_ENDPOINT_ID or "",
            model=settings.ARK_EMBEDDING_MODEL,
            dimension=settings.ARK_EMBEDDING_DIMENSION,
            base_url=settings.ARK_EMBEDDING_BASE_URL,
            timeout_seconds=settings.ARK_EMBEDDING_TIMEOUT_SECONDS,
            max_retries=settings.ARK_EMBEDDING_MAX_RETRIES,
            concurrency=settings.ARK_EMBEDDING_CONCURRENCY,
        )
    return _provider


def set_embedding_provider(provider: EmbeddingProvider | None) -> None:
    """替换进程级 Provider；测试与真实 Smoke Test 共用这个入口。"""

    global _provider
    _provider = provider
