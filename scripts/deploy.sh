# 生产部署脚本：版本化发布、数据库备份、独立迁移、健康检查、回滚。
#
# 用法：
#   ./scripts/deploy.sh deploy <image_tag>     # 发布指定版本（不可变 Tag）
#   ./scripts/deploy.sh rollback <image_tag>   # 回滚应用到旧版本（不做数据库 downgrade）
#   ./scripts/deploy.sh migrate                # 只执行数据库迁移（一次性容器）
#   ./scripts/deploy.sh backup                 # 只做数据库备份
#   ./scripts/deploy.sh status                 # 查看当前版本与服务状态
#
# 环境文件：仓库根目录 .env.production（由 deploy.sh 校验必填项，缺失即终止）。

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

COMPOSE="docker compose -f docker/compose.production.yml --env-file .env.production"
ENV_FILE=".env.production"
DEPLOY_DIR=".production"
BACKUP_DIR="$DEPLOY_DIR/backups"
VERSION_FILE="$DEPLOY_DIR/deployed-version"
HEALTH_TIMEOUT=180

log() { printf '[deploy] %s\n' "$*"; }
fail() { printf '[deploy][ERROR] %s\n' "$*" >&2; exit 1; }

# ------------------------------------------------------------------
# 环境校验：生产配置缺失时 fail closed
# ------------------------------------------------------------------
require_env() {
  [ -f "$ENV_FILE" ] || fail "缺少 $ENV_FILE；参考 .env.production.example 创建。"
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
  for var in BACKEND_IMAGE BACKEND_IMAGE_TAG FRONTEND_IMAGE FRONTEND_IMAGE_TAG \
             POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD \
             JWT_SECRET_KEY DEEPSEEK_API_KEY ARK_API_KEY \
             ARK_EMBEDDING_ENDPOINT_ID MCP_INTERNAL_TOKEN_SECRET; do
    [ -n "${!var:-}" ] || fail "$ENV_FILE 缺少必填变量 $var"
  done
}

check_secret_strength() {
  local var="$1" min="$2" value="${!1:-}"
  [ "${#value}" -ge "$min" ] || fail "$var 长度不足 $min 字符，拒绝弱密钥启动。"
}

compose() { $COMPOSE "$@"; }

# ------------------------------------------------------------------
# 数据库备份：pg_dump → 本地文件；保留最近 10 份
# ------------------------------------------------------------------
backup_db() {
  mkdir -p "$BACKUP_DIR"
  local ts backup_file
  ts="$(date +%Y%m%d_%H%M%S)"
  backup_file="$BACKUP_DIR/${POSTGRES_DB}_$ts.sql.gz"
  log "备份数据库 $POSTGRES_DB → $backup_file"
  compose exec -T postgres pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" | gzip > "$backup_file"
  [ -s "$backup_file" ] || fail "备份文件为空，终止发布。"
  log "备份完成：$(du -h "$backup_file" | cut -f1)"
  ls -1t "$BACKUP_DIR"/"${POSTGRES_DB}"_*.sql.gz 2>/dev/null | tail -n +11 | xargs -r rm -f
}

# ------------------------------------------------------------------
# 一次性迁移：独立容器执行 alembic upgrade head，失败即终止发布
# API 与 Worker 启动时不执行迁移（应用代码无自动迁移逻辑）
# ------------------------------------------------------------------
run_migrations() {
  log "执行数据库迁移（一次性容器，日志如下）"
  compose run --rm --no-deps \
    --name after-sales-migrate-$$ \
    api alembic upgrade head \
    || fail "数据库迁移失败，发布已终止（数据库未变更部分保持原状）。"
  log "迁移完成"
}

# ------------------------------------------------------------------
# 健康检查：等待所有服务 healthy
# ------------------------------------------------------------------
wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT))
  log "等待服务健康（最多 ${HEALTH_TIMEOUT}s）..."
  while [ $SECONDS -lt $deadline ]; do
    local unhealthy
    unhealthy=$(compose ps --format '{{.Name}} {{.Health}}' 2>/dev/null \
      | awk '$2 != "healthy" && $2 != "none" {print $1}')
    if [ -z "$unhealthy" ]; then
      log "全部服务健康。"
      return 0
    fi
    sleep 5
  done
  compose ps
  fail "服务健康检查超时：$unhealthy"
}

# ------------------------------------------------------------------
# 业务冒烟测试：经 nginx 入口验证前端与 API（无副作用请求）
# ------------------------------------------------------------------
smoke_test() {
  local port="${NGINX_HTTP_PORT:-80}"
  log "冒烟测试：GET http://127.0.0.1:${port}/ 与 /health/live"
  curl -fsS "http://127.0.0.1:${port}/" -o /dev/null \
    || fail "前端不可达"
  curl -fsS "http://127.0.0.1:${port}/health/live" \
    | grep -q '"status"' || fail "API 健康检查失败"
  log "冒烟测试通过"
}

record_version() {
  local tag="$1"
  mkdir -p "$DEPLOY_DIR"
  {
    echo "tag=$tag"
    echo "deployed_at=$(date -Iseconds)"
  } > "$VERSION_FILE"
  log "已记录部署版本: $tag"
}

current_version() {
  [ -f "$VERSION_FILE" ] && grep '^tag=' "$VERSION_FILE" | cut -d= -f2 || echo ""
}

# ------------------------------------------------------------------
# 命令
# ------------------------------------------------------------------
cmd_deploy() {
  local tag="${1:-}"
  [ -n "$tag" ] || fail "用法: $0 deploy <image_tag>"
  require_env
  check_secret_strength JWT_SECRET_KEY 32
  check_secret_strength MCP_INTERNAL_TOKEN_SECRET 32

  log "发布版本: ${tag}（API 与 Worker 使用 ${BACKEND_IMAGE}:${tag}）"

  # 1. 启动基础设施（幂等；首次部署也需要 postgres 在线才能备份与迁移）
  log "启动基础设施..."
  compose up -d --no-build postgres redis
  wait_healthy

  # 2. 备份数据库（发布前强制）
  backup_db

  # 2. 拉取指定版本镜像（显式 Tag，绝不使用 latest 兜底）
  log "拉取镜像..."
  compose pull --ignore-pull-failures api || true
  compose pull --ignore-pull-failures frontend || true
  docker image inspect "$BACKEND_IMAGE:$tag" >/dev/null 2>&1 \
    || fail "镜像 $BACKEND_IMAGE:$tag 不存在，请确认已发布。"
  docker image inspect "$FRONTEND_IMAGE:$tag" >/dev/null 2>&1 \
    || fail "镜像 $FRONTEND_IMAGE:$tag 不存在，请确认已发布。"

  # 3. 数据库迁移（独立执行，失败阻止后续部署）
  run_migrations

  # 4. 部署服务（Expand → Migrate → Contract：先应用后收敛）
  log "启动服务..."
  compose up -d --no-build

  # 5. 健康检查
  wait_healthy

  # 6. 冒烟测试
  smoke_test

  record_version "$tag"
  log "发布完成: $tag"
}

cmd_rollback() {
  local tag="${1:-}"
  [ -n "$tag" ] || fail "用法: $0 rollback <image_tag>"
  require_env

  log "回滚应用到版本: $tag"
  log "注意：本脚本不会执行数据库 downgrade；数据库结构只能向前迁移。"
  log "如旧版本代码不兼容当前数据库结构，请勿回滚（Expand → Migrate → Contract）。"

  backup_db

  compose up -d --no-build --force-recreate api agent-run-worker knowledge-worker outbox-worker after-sales-worker mcp-logistics-server frontend nginx \
    || fail "回滚失败"
  # 覆盖镜像 Tag 指定旧版本
  BACKEND_IMAGE="$BACKEND_IMAGE" BACKEND_IMAGE_TAG="$tag" \
    FRONTEND_IMAGE="$FRONTEND_IMAGE" FRONTEND_IMAGE_TAG="$tag" \
    $COMPOSE up -d --no-build --force-recreate api agent-run-worker knowledge-worker outbox-worker after-sales-worker mcp-logistics-server frontend nginx \
    || fail "回滚失败"
  wait_healthy
  smoke_test
  record_version "$tag"
  log "回滚完成: $tag"
}

cmd_migrate() {
  require_env
  backup_db
  run_migrations
}

cmd_backup() {
  require_env
  backup_db
}

cmd_status() {
  require_env
  log "当前部署版本: $(current_version || echo '未知')"
  compose ps
}

case "${1:-}" in
  deploy)   shift; cmd_deploy "$@" ;;
  rollback) shift; cmd_rollback "$@" ;;
  migrate)  cmd_migrate ;;
  backup)   cmd_backup ;;
  status)   cmd_status ;;
  *) fail "用法: $0 {deploy <tag> | rollback <tag> | migrate | backup | status}" ;;
esac
