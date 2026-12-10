# 后端生产镜像：API / 全部 Worker / MCP Server 复用同一镜像，由启动命令区分。
# Python 版本必须 >= 3.14（pyproject.toml requires-python），不能用 3.12。

FROM ghcr.io/astral-sh/uv:0.9 AS uv

# ---------- 依赖构建阶段：先只复制依赖清单，最大化层缓存 ----------
FROM python:3.14-slim AS builder

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# 先装依赖（不安装项目本身），依赖不变时这一层直接命中缓存
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# 再复制源码并安装项目本体（uv_build 后端）
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./
# 全新生产库的一次性引导脚本（权限目录 / 租户 / 管理员）
COPY bootstrap.py ./
COPY README.md ./
RUN uv sync --frozen --no-dev

# ---------- 运行阶段：不带源码构建工具、uv、测试依赖 ----------
FROM python:3.14-slim AS runtime

# psycopg（Checkpointer 连接池）运行时需要 libpq
RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 \
    && rm -rf /var/lib/apt/lists/*

# 非 root 用户运行
RUN groupadd --system appuser && useradd --system --gid appuser --home-dir /app appuser

WORKDIR /app

# stdout / stderr 不缓冲，日志实时输出（容器日志采集依赖）
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/app ./app
COPY --from=builder /app/migrations ./migrations
COPY --from=builder /app/alembic.ini ./alembic.ini
COPY --from=builder /app/bootstrap.py ./bootstrap.py

# RAG 原始文件目录：生产 Compose 挂载持久化 Volume 到这里
RUN mkdir -p /app/storage/knowledge && chown -R appuser:appuser /app/storage

USER appuser

EXPOSE 8000

# 默认启动 API；生产 Compose 中各服务显式覆盖 command：
#   API:      python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
#   Workers:  python -m app.workers.{agent_runs|knowledge_ingestion|outbox|after_sales}
#   MCP:      python -m app.mcp
#   迁移:     alembic upgrade head
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
