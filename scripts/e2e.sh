#!/usr/bin/env bash
# 浏览器 E2E 的隔离测试环境（可重复启动 / 一键回归）。
#
#   ./scripts/e2e.sh run     # 启动隔离环境 → Playwright → 清理（CI / 本地回归）
#   ./scripts/e2e.sh up      # 只启动环境（调试用）
#   ./scripts/e2e.sh down    # 清理环境
#
# 隔离原则：
# - PostgreSQL 使用独立容器、独立卷、独立端口与独立数据库名；
# - 不读取 .env / .env.production，全部配置由本脚本显式注入；
# - 模型与 Embedding 使用确定性 fake Provider（仅本环境），
#   但 API、Worker、数据库、Run/事件持久化与前端构建产物都是真实实现。

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="$ROOT_DIR/.e2e"
BACKEND_DIR="$ROOT_DIR/backend"
FRONTEND_DIR="$ROOT_DIR/frontend"

PG_CONTAINER="after-sales-e2e-pg"
PG_VOLUME="after-sales-e2e-pgdata"
PG_PORT="${E2E_PG_PORT:-55434}"
API_PORT="${E2E_API_PORT:-8010}"
WEB_PORT="${E2E_WEB_PORT:-4173}"
WORKER_METRICS_PORT="${E2E_WORKER_METRICS_PORT:-9201}"

DB_NAME="after_sales_agent_e2e"
DB_USER="e2e"
DB_PASSWORD="e2e_password"
DATABASE_URL="postgresql+asyncpg://${DB_USER}:${DB_PASSWORD}@127.0.0.1:${PG_PORT}/${DB_NAME}"

log() { printf '[e2e] %s\n' "$*"; }
fail() { printf '[e2e][ERROR] %s\n' "$*" >&2; exit 1; }

require_tools() {
  for tool in docker uv npm node; do
    command -v "$tool" >/dev/null 2>&1 || fail "缺少依赖：$tool"
  done
  docker info >/dev/null 2>&1 || fail "Docker 不可用"
}

stop_process() {
  local pid_file="$1"
  if [ -f "$pid_file" ]; then
    local pid
    pid="$(cat "$pid_file")"
    if kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      for _ in $(seq 1 20); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.2
      done
      kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$pid_file"
  fi
}

cleanup_stack() {
  stop_process "$STATE_DIR/web.pid"
  stop_process "$STATE_DIR/worker.pid"
  stop_process "$STATE_DIR/api.pid"
  docker rm -f "$PG_CONTAINER" >/dev/null 2>&1 || true
  docker volume rm -f "$PG_VOLUME" >/dev/null 2>&1 || true
}

wait_for_http() {
  local url="$1" name="$2"
  for _ in $(seq 1 120); do
    if curl -fsS "$url" >/dev/null 2>&1; then
      log "$name 就绪"
      return 0
    fi
    sleep 1
  done
  fail "$name 启动超时：$url"
}

start_postgres() {
  docker rm -f "$PG_CONTAINER" >/dev/null 2>&1 || true
  docker volume rm -f "$PG_VOLUME" >/dev/null 2>&1 || true
  log "启动隔离 PostgreSQL（端口 ${PG_PORT}，数据库 ${DB_NAME}）"
  docker run -d --name "$PG_CONTAINER" \
    -e POSTGRES_USER="$DB_USER" \
    -e POSTGRES_PASSWORD="$DB_PASSWORD" \
    -e POSTGRES_DB="$DB_NAME" \
    -p "127.0.0.1:${PG_PORT}:5432" \
    -v "${PG_VOLUME}:/var/lib/postgresql/data" \
    pgvector/pgvector:pg17 >/dev/null

  for _ in $(seq 1 60); do
    if docker exec "$PG_CONTAINER" pg_isready -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1; then
      log "PostgreSQL 就绪"
      return 0
    fi
    sleep 1
  done
  fail "PostgreSQL 启动超时"
}

export_test_env() {
  export DATABASE_URL
  export TEST_DATABASE_URL="$DATABASE_URL"
  export JWT_SECRET_KEY="e2e-jwt-secret-key-not-for-production-32"
  export DEEPSEEK_API_KEY="e2e-placeholder-key"
  export MCP_INTERNAL_TOKEN_SECRET="e2e-mcp-internal-token-secret-32chars"
  export AGENT_MODEL_PROVIDER="fake"
  export EMBEDDING_PROVIDER="fake"
  export OBSERVABILITY_TRACING_ENABLED="false"
  export OBSERVABILITY_LOG_EXPORT_ENABLED="false"
  export OBSERVABILITY_WORKER_METRICS_PORT="$WORKER_METRICS_PORT"
  export OBSERVABILITY_ENVIRONMENT="e2e"
  export REDIS_URL=""
  export E2E_PASSWORD="${E2E_PASSWORD:-E2ePassw0rd!}"
}

migrate_and_seed() {
  log "执行数据库迁移（全新空库）"
  (cd "$BACKEND_DIR" && uv run alembic upgrade head)
  log "初始化 E2E 合成租户与账号"
  (cd "$BACKEND_DIR" && uv run python tests/e2e_seed.py \
    --output "$FRONTEND_DIR/e2e/.seed.json")
}

start_api() {
  log "启动 FastAPI（端口 ${API_PORT}）"
  (cd "$BACKEND_DIR" && exec uv run uvicorn app.main:app \
    --host 127.0.0.1 --port "$API_PORT" >"$STATE_DIR/api.log" 2>&1) &
  echo $! >"$STATE_DIR/api.pid"
  wait_for_http "http://127.0.0.1:${API_PORT}/health/ready" "FastAPI"
}

start_worker() {
  log "启动 Agent Run Worker"
  (cd "$BACKEND_DIR" && exec uv run python -m app.workers.agent_runs \
    >"$STATE_DIR/worker.log" 2>&1) &
  echo $! >"$STATE_DIR/worker.pid"
  for _ in $(seq 1 60); do
    if curl -fsS "http://127.0.0.1:${WORKER_METRICS_PORT}/healthz" >/dev/null 2>&1; then
      log "Worker 就绪"
      return 0
    fi
    sleep 1
  done
  fail "Agent Run Worker 启动超时"
}

start_web() {
  log "构建前端生产产物并启动 preview（端口 ${WEB_PORT}）"
  if [ ! -d "$FRONTEND_DIR/node_modules" ]; then
    (cd "$FRONTEND_DIR" && npm ci)
  fi
  (cd "$FRONTEND_DIR" && npm run build)
  (cd "$FRONTEND_DIR" && BACKEND_URL="http://127.0.0.1:${API_PORT}" \
    exec npx vite preview --host 127.0.0.1 --port "$WEB_PORT" --strictPort \
    >"$STATE_DIR/web.log" 2>&1) &
  echo $! >"$STATE_DIR/web.pid"
  wait_for_http "http://127.0.0.1:${WEB_PORT}/" "前端"
}

start_stack() {
  require_tools
  mkdir -p "$STATE_DIR"
  cleanup_stack
  start_postgres
  export_test_env
  migrate_and_seed
  start_api
  start_worker
  start_web
}

run_tests() {
  log "运行 Playwright 浏览器 E2E"
  # 本地 macOS 可直接复用系统 Chrome（避免下载浏览器）；CI 会预先安装
  # Playwright 自带 Chromium，不会命中这个分支。
  if [ -z "${E2E_BROWSER_CHANNEL:-}" ] && [ -d "/Applications/Google Chrome.app" ]; then
    export E2E_BROWSER_CHANNEL="chrome"
  fi
  (cd "$FRONTEND_DIR" && E2E_BASE_URL="http://127.0.0.1:${WEB_PORT}" \
    npx playwright test)
}

case "${1:-run}" in
  up)
    start_stack
    log "环境已启动：前端 http://127.0.0.1:${WEB_PORT}，API http://127.0.0.1:${API_PORT}"
    log "日志目录：${STATE_DIR}（api.log / worker.log / web.log）"
    ;;
  down)
    cleanup_stack
    log "环境已清理"
    ;;
  run)
    trap cleanup_stack EXIT
    start_stack
    if run_tests; then
      log "Playwright E2E 全部通过"
    else
      log "Playwright E2E 失败：诊断材料见 artifacts/ 与 .e2e/*.log"
      exit 1
    fi
    ;;
  *)
    fail "用法: $0 {run|up|down}"
    ;;
esac
