#!/usr/bin/env bash
# 测试环境（staging）发布 / 健康检查 / 浏览器 Smoke / 应用回滚验证。
#
# 本脚本在本机使用 docker compose 复现 staging 的部署路径：
#   A 版本部署 → 冒烟 → B 版本部署 → 冒烟 → 回滚 A → 冒烟
# 并验证：数据库只向前迁移（无 downgrade）、Run/事件/业务数据不因回滚丢失。
#
# 说明：由于当前只有 main 的最新一次 GHCR 发布，A/B 两个版本使用「同一份
# 构建产物的两个不可变 Tag」来验证部署与回滚机制；这不代表回归了不同代码
# 版本，报告中会如实标注。
#
# 隔离：独立 Compose project、独立卷、独立数据库、独立端口 18080。
# 不读取 .env.production，也不会触碰既有 production compose 栈。

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

STATE_DIR="$ROOT_DIR/artifacts"
ENV_FILE="$ROOT_DIR/.env.staging"
DEPLOY_DIR="$ROOT_DIR/.staging"
BASE_URL="http://127.0.0.1:18080"
BACKEND_IMAGE="ghcr.io/7mus1c/after_sales_agent-backend"
FRONTEND_IMAGE="ghcr.io/7mus1c/after_sales_agent-frontend"
A_TAG="${A_TAG:-111111111111}"
B_TAG="${B_TAG:-222222222222}"
DB_NAME="after_sales_agent_staging"
DB_USER="staging"
ADMIN_PASSWORD="${STAGING_ADMIN_PASSWORD:-StagingPassw0rd!}"
E2E_INCLUDE_STAGING_SMOKE=1
TICKET_FILE="$STATE_DIR/staging-ticket.txt"
REPORT="$STATE_DIR/staging-verification.json"

export COMPOSE_PROJECT_NAME="after-sales-agent-staging-verify"
COMPOSE=(docker compose -f docker/compose.production.yml --env-file "$ENV_FILE")

log() { printf '[staging] %s\n' "$*"; }
fail() { printf '[staging][ERROR] %s\n' "$*" >&2; exit 1; }

write_env_file() {
  mkdir -p "$STATE_DIR"
  umask 077
  cat >"$ENV_FILE" <<EOF
BACKEND_IMAGE=${BACKEND_IMAGE}
BACKEND_IMAGE_TAG=${A_TAG}
FRONTEND_IMAGE=${FRONTEND_IMAGE}
FRONTEND_IMAGE_TAG=${A_TAG}
POSTGRES_DB=${DB_NAME}
POSTGRES_USER=${DB_USER}
POSTGRES_PASSWORD=staging_db_password_32chars_minimum
JWT_SECRET_KEY=staging-jwt-secret-key-32chars-minimum
DEEPSEEK_API_KEY=staging-placeholder-key
ARK_API_KEY=staging-placeholder-key
ARK_EMBEDDING_ENDPOINT_ID=staging-placeholder-endpoint
MCP_INTERNAL_TOKEN_SECRET=staging-mcp-internal-token-32chars
NGINX_HTTP_PORT=18080
AGENT_MODEL_PROVIDER=fake
EMBEDDING_PROVIDER=fake
OBSERVABILITY_ENVIRONMENT=staging
AGENT_EVAL_DATABASE_ALLOWLIST=
EOF
}

build_images() {
  log "构建 A/B 版本镜像（同一 Commit 的两个不可变 Tag）"
  docker build -t "${BACKEND_IMAGE}:${A_TAG}" backend
  docker build -t "${FRONTEND_IMAGE}:${A_TAG}" frontend
  docker tag "${BACKEND_IMAGE}:${A_TAG}" "${BACKEND_IMAGE}:${B_TAG}"
  docker tag "${FRONTEND_IMAGE}:${A_TAG}" "${FRONTEND_IMAGE}:${B_TAG}"
}

deploy() {
  local tag="$1"
  log "部署版本 $tag"
  DEPLOY_ENV_FILE=".env.staging" DEPLOY_DIR=".staging" \
    ./scripts/deploy.sh deploy "$tag"
}

rollback() {
  local tag="$1"
  log "回滚到版本 ${tag}（不执行数据库 downgrade）"
  DEPLOY_ENV_FILE=".env.staging" DEPLOY_DIR=".staging" \
    ./scripts/deploy.sh rollback "$tag"
}

bootstrap_admin() {
  log "初始化 staging 管理员账号"
  "${COMPOSE[@]}" run --rm --no-deps -T api python bootstrap.py \
    --tenant-code staging-e2e \
    --tenant-name "Staging E2E" \
    --admin-username staging_admin \
    --admin-email staging_admin@example.com \
    --admin-password "$ADMIN_PASSWORD"
}

browser_smoke() {
  local label="$1" expected_ticket="${2:-}"
  log "浏览器 Smoke：$label"
  rm -f "$TICKET_FILE"
  (
    cd frontend
    E2E_BASE_URL="$BASE_URL" \
      E2E_INCLUDE_STAGING_SMOKE=1 \
      E2E_SMOKE_TENANT_CODE=staging-e2e \
      E2E_SMOKE_USERNAME=staging_admin \
      E2E_SMOKE_PASSWORD="$ADMIN_PASSWORD" \
      E2E_EXPECT_TICKET="$expected_ticket" \
      E2E_TICKET_FILE="$TICKET_FILE" \
      E2E_BROWSER_CHANNEL="${E2E_BROWSER_CHANNEL:-}" \
      npx playwright test e2e/staging-smoke.spec.ts --reporter=list
  )
  [ -s "$TICKET_FILE" ] || fail "Smoke 未写出工单标题（${label}）"
  cat "$TICKET_FILE"
}

schema_version() {
  "${COMPOSE[@]}" exec -T postgres psql -U "$DB_USER" -d "$DB_NAME" -tAc \
    "select version_num from alembic_version"
}

row_count() {
  "${COMPOSE[@]}" exec -T postgres psql -U "$DB_USER" -d "$DB_NAME" -tAc \
    "select count(*) from $1"
}

health_checks() {
  local label="$1"
  for path in "/" "/health/live" "/health/ready"; do
    for _ in $(seq 1 30); do
      if curl -fsS "${BASE_URL}${path}" -o /dev/null; then
        continue 2
      fi
      sleep 2
    done
    fail "健康检查失败（${label}）：${BASE_URL}${path}"
  done
  log "健康检查通过：$label"
}

main() {
  command -v docker >/dev/null 2>&1 || fail "缺少 docker"
  command -v curl >/dev/null 2>&1 || fail "缺少 curl"
  # 本地 macOS 复用系统 Chrome；CI/服务器需提前安装 Playwright Chromium。
  if [ -z "${E2E_BROWSER_CHANNEL:-}" ] && [ -d "/Applications/Google Chrome.app" ]; then
    export E2E_BROWSER_CHANNEL="chrome"
  fi

  write_env_file
  build_images

  log "清理旧的 staging 验证栈（独立 project）"
  "${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true

  deploy "$A_TAG"
  health_checks "版本 A"
  bootstrap_admin

  local ticket_a
  ticket_a="$(browser_smoke "版本 A" | tail -1)"
  log "版本 A 工单：${ticket_a}"

  local schema_before counts_before
  schema_before="$(schema_version)"
  counts_before="$(row_count tickets):$(row_count agent_runs):$(row_count run_events):$(row_count checkpoints)"
  log "A 版本 schema=$schema_before counts=$counts_before"

  deploy "$B_TAG"
  health_checks "版本 B"
  local ticket_b
  ticket_b="$(browser_smoke "版本 B" "$ticket_a" | tail -1)"
  log "版本 B 新增工单：${ticket_b}（版本 A 数据仍在）"

  local schema_after_b
  schema_after_b="$(schema_version)"
  [ "$schema_after_b" = "$schema_before" ] \
    || fail "版本 B 部署后 schema 变化：$schema_before → $schema_after_b"

  rollback "$A_TAG"
  health_checks "回滚到 A"
  browser_smoke "回滚到 A（校验 A/B 数据仍在）" "$ticket_a" >/dev/null

  local schema_after_rollback counts_after deployed_tag
  schema_after_rollback="$(schema_version)"
  [ "$schema_after_rollback" = "$schema_before" ] \
    || fail "回滚后 schema 不一致：$schema_before → $schema_after_rollback"
  counts_after="$(row_count tickets):$(row_count agent_runs):$(row_count run_events):$(row_count checkpoints)"
  deployed_tag="$(grep '^tag=' "$DEPLOY_DIR/deployed-version" | cut -d= -f2)"

  local before_tickets after_tickets
  before_tickets="${counts_before%%:*}"
  after_tickets="${counts_after%%:*}"
  [ "$after_tickets" -ge "$before_tickets" ] \
    || fail "回滚后工单数量减少：$before_tickets → $after_tickets"

  cat >"$REPORT" <<EOF
{
  "staging_project": "${COMPOSE_PROJECT_NAME}",
  "base_url": "${BASE_URL}",
  "version_a": "${A_TAG}",
  "version_b": "${B_TAG}",
  "health_checks": "passed",
  "browser_smoke_a": "passed",
  "browser_smoke_b": "passed",
  "browser_smoke_rollback": "passed",
  "schema_version_before": "${schema_before}",
  "schema_version_after_rollback": "${schema_after_rollback}",
  "database_downgrade": "none",
  "rows_before": "${counts_before}",
  "rows_after_rollback": "${counts_after}",
  "deployed_version_after_rollback": "${deployed_tag}",
  "ticket_a": "${ticket_a}",
  "ticket_b": "${ticket_b}"
}
EOF
  log "回滚验证完成：schema 未回退，数据未丢失，当前部署版本=${deployed_tag}"
  log "报告：${REPORT}"

  if [ "${STAGING_VERIFY_TEARDOWN:-0}" = "1" ]; then
    "${COMPOSE[@]}" down -v --remove-orphans
    log "已清理 staging 验证栈"
  else
    log "保留 staging 验证栈（端口 18080）；清理：COMPOSE_PROJECT_NAME=${COMPOSE_PROJECT_NAME} docker compose -f docker/compose.production.yml --env-file .env.staging down -v"
  fi
}

main "$@"
