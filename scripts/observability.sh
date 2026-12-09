#!/usr/bin/env bash
# 本地可观测性栈管理脚本（Tempo / Prometheus / Loki / OpenTelemetry Collector / Grafana）。
#
# 与 scripts/dev.sh 完全独立：
#   - 业务进程（API / Worker / PostgreSQL / Redis）仍由 dev.sh 管理；
#   - 本脚本只启动观测容器，观测栈挂掉不影响业务运行。
#
# 用法：
#   ./scripts/observability.sh up       启动观测栈（首次自动生成 Grafana 随机密码）
#   ./scripts/observability.sh down     停止观测栈（保留数据卷）
#   ./scripts/observability.sh logs [服务] 查看日志，缺省跟随全部
#   ./scripts/observability.sh status   查看容器与端点状态
#   ./scripts/observability.sh reset --yes  停止并删除观测数据卷（不可恢复）

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OBS_DIR="$ROOT/observability"
COMPOSE_FILE="$OBS_DIR/docker-compose.yml"
ENV_FILE="${OBS_ENV_FILE:-$ROOT/.dev/observability.env}"
GRAFANA_PORT="${GRAFANA_PORT:-3000}"
OTLP_HTTP_PORT="${OTLP_HTTP_PORT:-4318}"

info() { printf '%s\n' "$*"; }
fail() { printf '[FAIL] %s\n' "$*" >&2; exit 1; }

require_docker() {
    command -v docker >/dev/null 2>&1 || fail "未找到 docker，请先安装 Docker Desktop。"
    docker info >/dev/null 2>&1 || fail "Docker 未运行，请先启动 Docker Desktop。"
}

generate_password() {
    # 不依赖 /dev/urandom（部分受限环境不可读），优先使用 Python secrets。
    if command -v python3 >/dev/null 2>&1; then
        python3 -c 'import secrets; print(secrets.token_hex(12))'
    elif command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 12
    else
        printf '%s%s' "$(date +%s)" "$$"
    fi
}

ensure_env_file() {
    mkdir -p "$(dirname "$ENV_FILE")"
    if [ -f "$ENV_FILE" ]; then
        return 0
    fi
    local password
    password="$(generate_password)"
    umask 077
    {
        printf 'GRAFANA_ADMIN_USER=admin\n'
        printf 'GRAFANA_ADMIN_PASSWORD=%s\n' "$password"
        printf 'GRAFANA_PORT=%s\n' "$GRAFANA_PORT"
        printf 'OTLP_HTTP_PORT=%s\n' "$OTLP_HTTP_PORT"
    } > "$ENV_FILE"
    info "已生成 Grafana 本地密码文件：$ENV_FILE"
}

compose() {
    docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" "$@"
}

wait_for_grafana() {
    local url="http://127.0.0.1:${GRAFANA_PORT}/api/health"
    for _ in $(seq 1 60); do
        if curl -fsS "$url" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    info "警告：Grafana 在 60 秒内未就绪，请用 status/logs 子命令排查。"
}

cmd_up() {
    require_docker
    ensure_env_file
    compose config -q || fail "Compose 配置校验失败。"
    compose up -d
    wait_for_grafana
    info "[OK] 观测栈已启动。"
    info "  Grafana     http://127.0.0.1:${GRAFANA_PORT}"
    info "  OTLP HTTP   http://127.0.0.1:${OTLP_HTTP_PORT}"
    info "  账号密码见 $ENV_FILE"
    info ""
    info "下一步：在根目录 .env 或进程环境变量中设置"
    info "  OBSERVABILITY_TRACING_ENABLED=true"
    info "  OBSERVABILITY_OTLP_ENDPOINT=http://127.0.0.1:${OTLP_HTTP_PORT}"
    info "然后重启 API 与 Worker（make dev-down && make dev）。"
}

cmd_down() {
    require_docker
    [ -f "$ENV_FILE" ] || info "未找到 $ENV_FILE，按默认配置停止。"
    compose down
    info "[OK] 观测栈已停止（数据卷保留）。"
}

cmd_logs() {
    require_docker
    compose logs -f --tail=100 "$@"
}

cmd_status() {
    require_docker
    compose ps
    info ""
    local grafana="http://127.0.0.1:${GRAFANA_PORT}/api/health"
    if curl -fsS "$grafana" >/dev/null 2>&1; then
        info "[OK]   grafana        $grafana"
    else
        info "[DOWN] grafana        $grafana"
    fi
    if curl -fsS "http://127.0.0.1:8000/metrics" >/dev/null 2>&1; then
        info "[OK]   api metrics    http://127.0.0.1:8000/metrics"
    else
        info "[DOWN] api metrics    http://127.0.0.1:8000/metrics（API 未启动）"
    fi
    if curl -fsS "http://127.0.0.1:9101/metrics" >/dev/null 2>&1; then
        info "[OK]   worker metrics http://127.0.0.1:9101/metrics"
    else
        info "[DOWN] worker metrics http://127.0.0.1:9101/metrics（Worker 未启动）"
    fi
}

cmd_reset() {
    require_docker
    if [ "${1:-}" != "--yes" ]; then
        fail "reset 会删除观测数据卷，请确认后使用：./scripts/observability.sh reset --yes"
    fi
    compose down -v
    info "[OK] 观测栈与数据卷已删除。"
}

case "${1:-}" in
    up) shift; cmd_up "$@" ;;
    down) shift; cmd_down "$@" ;;
    logs) shift; cmd_logs "$@" ;;
    status) shift; cmd_status "$@" ;;
    reset) shift; cmd_reset "$@" ;;
    *)
        info "用法：$0 {up|down|logs|status|reset --yes}"
        exit 1
        ;;
esac
