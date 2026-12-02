# BaseSettings 配置模型基类 SettingsConfigDict 配置行为字典
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """项目配置管理类。"""

    # PostgreSQL 异步连接地址
    DATABASE_URL: str
    TEST_DATABASE_URL: str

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

    AGENT_RUN_TIMEOUT_SECONDS: int = Field(default=120, gt=0)

    model_config = SettingsConfigDict(
        # 从项目根目录的 .env 文件读取配置
        env_file="../.env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


# 创建全局配置对象
settings = Settings()
