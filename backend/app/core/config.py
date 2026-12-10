# BaseSettings 配置模型基类 SettingsConfigDict 配置行为字典
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """项目配置管理类。"""

    # 调试开关：控制 SQL echo 等开发期行为；生产环境保持 False。
    DEBUG: bool = False

    # PostgreSQL 异步连接地址
    DATABASE_URL: str
    # 测试数据库连接地址：仅测试进程与初始化脚本使用。
    # 生产 API / Worker 不需要持有测试库凭据，因此不再作为必填配置；
    # tests/fixtures 与 tests/init_test_db.py 会在缺失时显式报错（fail closed）。
    TEST_DATABASE_URL: str | None = None

    # JWT 身份认证配置
    # JWT 签名密钥
    JWT_SECRET_KEY: str
    # 签名算法
    JWT_ALGORITHM: str = "HS256"
    # JWT 访问令牌过期时间（分钟）
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 30

    # DeepSeek API 密钥
    DEEPSEEK_API_KEY: str
    # DeepSeek 模型
    DEEPSEEK_MODEL: str = "deepseek-flash"
    # 模型提供方：默认接入真实 DeepSeek。
    # 仅 E2E / 预发环境可显式切换为 fake（确定性输出，不发起外部请求）；
    # 默认值必须是 deepseek，绝不能因为缺少配置而静默降级成测试模型。
    AGENT_MODEL_PROVIDER: str = "deepseek"

    AGENT_RUN_TIMEOUT_SECONDS: int = Field(default=120, gt=0)

    # 人工审批的默认过期时间（秒）。
    AGENT_APPROVAL_TIMEOUT_SECONDS: int = Field(default=3600, gt=0)

    # 恢复任务的租约时长（秒）与最大恢复次数。
    AGENT_RECOVERY_LEASE_SECONDS: int = Field(default=60, gt=0)
    AGENT_RECOVERY_MAX_ATTEMPTS: int = Field(default=3, gt=0)

    # 高风险工具执行前的人工审批开关。
    AGENT_APPROVAL_ENABLED: bool = True

    # ------------------------------------------------------------------
    # 8.20 Agent 评估环境准入
    # ------------------------------------------------------------------
    # 允许执行真实评估的数据库**精确白名单**（逗号分隔，区分大小写）。
    # 默认为空 = 一律拒绝：普通生产库不会因为名字里含 test/eval 就通过。
    # 例：AGENT_EVAL_DATABASE_ALLOWLIST=after_sales_agent_test
    AGENT_EVAL_DATABASE_ALLOWLIST: str = ""
    # 合成租户标识：租户 code 从开头命中任一前缀才算合成租户；
    # 也可以用白名单显式列出允许的租户 code 或租户 ID（精确匹配）。
    AGENT_EVAL_TENANT_MARKERS: str = "pytest-,eval-"
    AGENT_EVAL_TENANT_ALLOWLIST: str = ""
    # 合成订单标识：order_no 从开头命中任一前缀才算合成订单；
    # 白名单可列出允许的 order_no 或订单 ID（精确匹配）。
    AGENT_EVAL_ORDER_MARKERS: str = "EVAL-,eval-"
    AGENT_EVAL_ORDER_ALLOWLIST: str = ""

    # ------------------------------------------------------------------
    # 8.21 项目级可观测性（OpenTelemetry / Prometheus / 结构化日志）
    # ------------------------------------------------------------------
    # 链路追踪默认关闭：未部署观测基础设施时不会产生任何导出开销。
    OBSERVABILITY_TRACING_ENABLED: bool = False
    # OTLP HTTP 端点（Collector 默认监听 4318）；追踪与日志共用。
    OBSERVABILITY_OTLP_ENDPOINT: str = "http://127.0.0.1:4318"
    # 采样率：本地默认全量采样，生产按需下调。
    OBSERVABILITY_TRACE_SAMPLE_RATIO: float = Field(default=1.0, ge=0.0, le=1.0)
    # 导出队列上限与导出超时：队列满时丢弃新 Span，绝不阻塞业务线程。
    OBSERVABILITY_TRACE_MAX_QUEUE_SIZE: int = Field(default=2048, gt=0)
    OBSERVABILITY_EXPORT_TIMEOUT_SECONDS: float = Field(default=5.0, gt=0, le=60)
    # 结构化日志：始终输出 JSON 到 stdout；日志级别可独立配置。
    OBSERVABILITY_LOG_LEVEL: str = "INFO"
    # 是否额外通过 OTLP 把日志发送到 Collector（由 Collector 写入 Loki）。
    OBSERVABILITY_LOG_EXPORT_ENABLED: bool = True
    # Worker 指标与健康检查的本地监听地址（Prometheus 直接抓取）。
    OBSERVABILITY_WORKER_METRICS_HOST: str = "127.0.0.1"
    OBSERVABILITY_WORKER_METRICS_PORT: int = Field(default=9101, gt=0, lt=65536)
    # 独立心跳任务的周期（秒）：必须明显小于 WorkerHealth 的 30 秒阈值，
    # 这样执行长任务时也不会被误判为失活。
    OBSERVABILITY_WORKER_HEARTBEAT_INTERVAL_SECONDS: float = Field(
        default=5.0, gt=0, le=300
    )
    # 依赖健康探测周期（秒）。
    OBSERVABILITY_HEALTH_INTERVAL_SECONDS: int = Field(default=15, ge=5, le=300)
    # 优雅退出宽限期（秒）：SIGTERM 后允许当前任务继续执行的最长时间；
    # 超时后取消任务，交由租约过期与崩溃恢复机制接管。
    WORKER_SHUTDOWN_GRACE_SECONDS: float = Field(default=30.0, gt=0, le=600)
    # 服务名与环境：写入 Resource 与日志字段，不作为高基数 Label。
    OBSERVABILITY_SERVICE_NAME: str = "after-sales-agent"
    OBSERVABILITY_ENVIRONMENT: str = "development"
    # Redis 仅用于依赖健康检查：当前业务代码不依赖 Redis。
    REDIS_URL: str | None = None

    # ------------------------------------------------------------------
    # 8.18 复杂投诉研判（Deep Agents + Subagents）
    # ------------------------------------------------------------------
    # 只有确定性路由判定为复杂投诉时才进入多 Agent 研判；
    # 普通查询继续走原有单 Agent 图。
    COMPLAINT_TRIAGE_ENABLED: bool = True
    # 研判协议版本：写入报告与 Trace Metadata，便于对比不同口径。
    COMPLAINT_TRIAGE_PROTOCOL_VERSION: str = "1.0"

    # ------------------------------------------------------------------
    # LangSmith LLM 可观测性
    # ------------------------------------------------------------------
    # 默认关闭；开启后把下面三项导出为进程环境变量，供 LangChain/LangGraph 使用。
    LANGSMITH_TRACING: bool = False
    LANGSMITH_API_KEY: str | None = None
    LANGSMITH_PROJECT: str = "after-sales-agent"
    LANGSMITH_ENDPOINT: str | None = None
    # task_id 假名化专用 HMAC 密钥；缺失时相关 task_id 会被丢弃而非降级哈希。
    LANGSMITH_TASK_ID_HMAC_KEY: str | None = None

    # ------------------------------------------------------------------
    # MCP 独立物流服务（Streamable HTTP）
    # ------------------------------------------------------------------
    # 服务间身份令牌签名密钥：必须与用户 JWT 密钥分离，长度至少 32 字符。
    # 未配置时 MCP Server 拒绝启动，MCP Client 明确报配置错误，绝不放行。
    MCP_INTERNAL_TOKEN_SECRET: str | None = None
    MCP_INTERNAL_TOKEN_ISSUER: str = "after-sales-agent"
    MCP_INTERNAL_TOKEN_AUDIENCE: str = "after-sales-mcp"
    # 内部令牌有效期（秒）：只覆盖一次只读查询，跨 Run 不复用。
    MCP_INTERNAL_TOKEN_TTL_SECONDS: int = Field(default=60, gt=0, le=600)

    MCP_LOGISTICS_HOST: str = "127.0.0.1"
    MCP_LOGISTICS_PORT: int = Field(default=8100, gt=0, lt=65536)
    MCP_LOGISTICS_PATH: str = "/mcp"
    # 显式覆盖完整 URL；缺省由 host / port / path 拼接。
    MCP_LOGISTICS_URL: str | None = None

    # MCP Client 单次操作超时（秒）与只读工具有限重试次数。
    MCP_CLIENT_TIMEOUT_SECONDS: float = Field(default=10.0, gt=0, le=120)
    MCP_CLIENT_MAX_RETRIES: int = Field(default=1, ge=0, le=3)

    @property
    def mcp_logistics_url(self) -> str:
        """MCP 物流服务地址；生产环境可通过 MCP_LOGISTICS_URL 覆盖。"""

        if self.MCP_LOGISTICS_URL:
            return self.MCP_LOGISTICS_URL
        path = self.MCP_LOGISTICS_PATH
        if not path.startswith("/"):
            path = f"/{path}"
        return (
            f"http://{self.MCP_LOGISTICS_HOST}:{self.MCP_LOGISTICS_PORT}{path}"
        )

    # ------------------------------------------------------------------
    # RAG 知识库 / 火山引擎 Ark Embedding
    # ------------------------------------------------------------------
    # Ark API Key 与推理接入点 ID。缺失时 Embedding Provider 会显式报错，
    # 绝不静默回退到 Fake Provider。
    ARK_API_KEY: str | None = None
    ARK_EMBEDDING_ENDPOINT_ID: str | None = None
    # Embedding 提供方：默认 ark。仅 E2E / 预发环境可显式切换为 fake，
    # 使用确定性向量（维度仍与 ARK_EMBEDDING_DIMENSION 一致），
    # 保证 pgvector 检索链路真实执行但不依赖外部配额。
    EMBEDDING_PROVIDER: str = "ark"
    # Ark 多模态 Embedding 服务地址与模型标识。
    ARK_EMBEDDING_BASE_URL: str = "https://ark.cn-beijing.volces.com/api/v3"
    ARK_EMBEDDING_MODEL: str = "doubao-embedding-vision-250615"
    # 向量维度：已用真实 Endpoint 做 Smoke Test 确认 doubao-embedding-vision
    # 返回 2048 维 dense embedding（2026-12-07）。该值同时用于 pgvector 列定义，
    # 更换 Endpoint / 模型时必须重新确认维度并新建索引空间。
    # 迁移与运行时统一读取 ARK_EMBEDDING_DIMENSION；数据库列维度由迁移固化，
    # 改这里不会改变已有列，Worker 启动时会与数据库实际维度比对并拒绝分叉。
    ARK_EMBEDDING_DIMENSION: int = Field(default=2048, gt=0)
    # 单次请求超时（秒）与可恢复错误的最大重试次数。
    ARK_EMBEDDING_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0)
    ARK_EMBEDDING_MAX_RETRIES: int = Field(default=3, ge=0, le=10)
    # 文档批量 Embedding 时的并发请求数：多模态接口一次只接受一条输入，
    # 批量能力由这里的受控并发实现。
    ARK_EMBEDDING_CONCURRENCY: int = Field(default=4, ge=1, le=16)

    # 本地文件存储根目录（相对 backend 工作目录或绝对路径）。
    KNOWLEDGE_STORAGE_ROOT: str = "storage/knowledge"
    # 上传文件大小上限（MB）。
    KNOWLEDGE_MAX_FILE_SIZE_MB: int = Field(default=20, gt=0, le=200)
    # 切片参数：目标字符数与相邻切片重叠字符数。
    KNOWLEDGE_CHUNK_SIZE: int = Field(default=800, ge=100, le=4000)
    KNOWLEDGE_CHUNK_OVERLAP: int = Field(default=120, ge=0, le=1000)
    # 检索默认 Top-K、允许的最大 Top-K 与余弦相似度阈值。
    # 0.35 来自首期真实 Ark 基线：相关问句得分约 0.42-0.73，
    # 无关问句约 0.30-0.32。语料变化后应通过评估脚本重新校准。
    KNOWLEDGE_TOP_K_DEFAULT: int = Field(default=5, ge=1, le=20)
    KNOWLEDGE_TOP_K_MAX: int = Field(default=10, ge=1, le=50)
    KNOWLEDGE_SCORE_THRESHOLD: float = Field(default=0.35, ge=-1.0, le=1.0)
    # 摄取任务租约时长、最大尝试次数与重试退避（秒）。
    KNOWLEDGE_INGESTION_LEASE_SECONDS: int = Field(default=120, gt=0)
    KNOWLEDGE_INGESTION_MAX_ATTEMPTS: int = Field(default=3, gt=0)
    KNOWLEDGE_INGESTION_RETRY_DELAY_SECONDS: int = Field(default=30, ge=0)
    # 单批送给 Provider 的文本数量（Provider 内部再按并发数拆分请求）。
    KNOWLEDGE_EMBEDDING_BATCH_SIZE: int = Field(default=8, ge=1, le=64)

    model_config = SettingsConfigDict(
        # 从项目根目录的 .env 文件读取配置
        env_file="../.env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


# 创建全局配置对象
settings = Settings()
