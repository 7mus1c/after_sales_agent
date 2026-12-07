#!/usr/bin/env bash
# 统一开发环境管理脚本。
#
# 子命令：
#   up       启动基础设施（PostgreSQL + pgvector / Redis）+ 迁移 + API + 前端 + 全部 Worker
#   down     停止本脚本启动的应用进程（不动容器、不动数据）
#   logs     查看或跟随各服务日志（参数：服务名）
#   status   检查基础设施、API、前端与各 Worker 的运行状态
#
# 设计原则：
# 1. 只管理本脚本启动的进程：PID 文件同时记录进程启动时间与命令行特征，
#    终止前二次校验，避免 PID 复用导致误杀用户手工启动的进程。
# 2. 不使用进程管理框架，不引入额外依赖；日志与 PID 全部放在 .dev/ 下（已 gitignore）。
# 3. 不执行 docker compose down -v，不删除任何数据库卷或数据。

set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEV_DIR="$ROOT/.dev"
LOG_DIR="$DEV_DIR/logs"
PID_DIR="$DEV_DIR/pids"
ENV_FILE="$ROOT/.env"
COMPOSE_FILE="$ROOT/docker/docker-compose.yml"
COMPOSE=(docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE")

# 服务顺序：基础设施 → API → 前端 → Worker。
SERVICES="api frontend knowledge-worker agent-run-worker outbox-worker after-sales-worker"
WORKERS="knowledge-worker agent-run-worker outbox-worker after-sales-worker"

BACKEND_PORT="${BACKEND_PORT:-8000}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"

mkdir -p "$LOG_DIR" "$PID_DIR"

# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

# 从 .env 读取键值（不 source，避免执行文件内容；去首尾引号）。
env_get() {
    [ -f "$ENV_FILE" ] || return 0
    grep -E "^[[:space:]]*$1=" "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- |
        sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

info() { printf '%s\n' "$*"; }
ok_line() { printf '[OK]   %-18s %s\n' "$1" "$2"; }
fail_line() { printf '[FAIL] %-18s %s\n' "$1" "$2"; }

# 每个服务的工作目录。
service_cwd() {
    case "$1" in
        frontend) info "$ROOT/frontend" ;;
        *) info "$ROOT/backend" ;;
    esac
}

# 每个服务的真实启动命令（与仓库现有入口保持一致）。
service_cmd() {
    case "$1" in
        api) info ".venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port $BACKEND_PORT" ;;
        # 直接执行 vite（而不是经 npm 包装），进程命令行与 PID 一一对应，
        # 便于状态校验与精准终止。
        frontend) info "./node_modules/.bin/vite --host 127.0.0.1 --port $FRONTEND_PORT --strictPort" ;;
        knowledge-worker) info ".venv/bin/python -m app.workers.knowledge_ingestion" ;;
        agent-run-worker) info ".venv/bin/python -m app.workers.agent_runs" ;;
        outbox-worker) info ".venv/bin/python -m app.workers.outbox" ;;
        after-sales-worker) info ".venv/bin/python -m app.workers.after_sales" ;;
    esac
}

# 命令行特征：用于校验 PID 没有被系统复用给别的进程。
service_sig() {
    case "$1" in
        api) info "app.main:app" ;;
        frontend) info "vite" ;;
        knowledge-worker) info "app.workers.knowledge_ingestion" ;;
        agent-run-worker) info "app.workers.agent_runs" ;;
        outbox-worker) info "app.workers.outbox" ;;
        after-sales-worker) info "app.workers.after_sales" ;;
    esac
}

pid_file() { info "$PID_DIR/$1.pid"; }

pid_value() { cut -d'|' -f1 "$(pid_file "$1")" 2>/dev/null; }
pid_start() { cut -d'|' -f2 "$(pid_file "$1")" 2>/dev/null; }

# 进程是否确实由本脚本启动且仍存活：PID 存在 + 启动时间一致 + 命令行匹配。
pid_alive() {
    local name="$1" pid start current
    pid="$(pid_value "$name")"
    [ -n "$pid" ] || return 1
    start="$(pid_start "$name")"
    kill -0 "$pid" 2>/dev/null || return 1
    current="$(ps -p "$pid" -o lstart= 2>/dev/null | sed -e 's/^ *//' -e 's/ *$//')"
    [ -n "$current" ] || return 1
    [ "$current" = "$start" ] || return 1
    ps -p "$pid" -o command= 2>/dev/null | grep -q -- "$(service_sig "$name")" || return 1
    return 0
}

# 递归终止进程树：uvicorn / vite 可能派生子进程。
kill_tree() {
    local pid="$1" signal="$2" child
    for child in $(pgrep -P "$pid" 2>/dev/null || true); do
        kill_tree "$child" "$signal"
    done
    kill -"$signal" "$pid" 2>/dev/null || true
}

port_in_use() {
    lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1
}

wait_http() {
    local url="$1" timeout="${2:-45}" i=0
    while [ "$i" -lt "$timeout" ]; do
        if curl -fsS --max-time 2 "$url" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
        i=$((i + 1))
    done
    return 1
}

http_code() {
    curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$1" 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# 基础设施
# ---------------------------------------------------------------------------

wait_for_postgres() {
    local user db i=0
    user="$(env_get POSTGRES_USER)"
    db="$(env_get POSTGRES_DB)"
    user="${user:-postgres}"
    db="${db:-postgres}"
    while [ "$i" -lt 60 ]; do
        if "${COMPOSE[@]}" exec -T postgres pg_isready -U "$user" -d "$db" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
        i=$((i + 1))
    done
    return 1
}

wait_for_redis() {
    local i=0
    while [ "$i" -lt 30 ]; do
        if "${COMPOSE[@]}" exec -T redis redis-cli ping 2>/dev/null | grep -q PONG; then
            return 0
        fi
        sleep 1
        i=$((i + 1))
    done
    return 1
}

infra_up() {
    if ! command -v docker >/dev/null 2>&1; then
        info "错误：未找到 docker，请先安装 Docker Desktop。"
        return 1
    fi
    if ! docker info >/dev/null 2>&1; then
        info "错误：Docker daemon 未运行，请先启动 Docker Desktop。"
        return 1
    fi
    info "启动基础设施（PostgreSQL + pgvector、Redis）…"
    if ! "${COMPOSE[@]}" up -d; then
        info "错误：docker compose up 失败，请检查 docker/docker-compose.yml 与根目录 .env。"
        return 1
    fi
    if ! wait_for_postgres; then
        info "错误：PostgreSQL 60 秒内未就绪。查看容器日志："
        info "  ${COMPOSE[*]} logs postgres"
        return 1
    fi
    if ! wait_for_redis; then
        info "错误：Redis 30 秒内未就绪。查看容器日志："
        info "  ${COMPOSE[*]} logs redis"
        return 1
    fi
    info "基础设施已就绪。"
    return 0
}

run_migrations() {
    if [ ! -x "$ROOT/backend/.venv/bin/alembic" ]; then
        info "错误：未找到 backend/.venv，请先在 backend 目录执行 uv sync。"
        return 1
    fi
    info "应用数据库迁移（alembic upgrade head）…"
    if ! (cd "$ROOT/backend" && .venv/bin/alembic upgrade head); then
        info "错误：数据库迁移失败，请检查 DATABASE_URL 与迁移脚本。"
        return 1
    fi
    info "数据库迁移完成。"
    return 0
}

# ---------------------------------------------------------------------------
# 应用进程
# ---------------------------------------------------------------------------

start_service() {
    local name="$1" cwd cmd log pid start
    cwd="$(service_cwd "$name")"
    cmd="$(service_cmd "$name")"
    log="$LOG_DIR/$name.log"
    : >"$log"

    (cd "$cwd" && eval "exec $cmd") >>"$log" 2>&1 &
    pid=$!
    sleep 0.3
    start="$(ps -p "$pid" -o lstart= 2>/dev/null | sed -e 's/^ *//' -e 's/ *$//')"
    printf '%s|%s|%s\n' "$pid" "$start" "$(service_sig "$name")" >"$(pid_file "$name")"
    printf '  %-18s PID=%-7s 已启动\n' "$name" "$pid"
}

tail_log() {
    tail -n 40 "$LOG_DIR/$1.log" 2>/dev/null || true
}

fail_service() {
    local name="$1"
    info ""
    info "错误：$name 启动失败，最近日志（$LOG_DIR/$name.log）："
    info "------------------------------------------------------------------"
    tail_log "$name"
    info "------------------------------------------------------------------"
    dev_down_internal
    exit 1
}

dev_down_internal() {
    local name pid i remaining
    # 先 SIGTERM，让 uvicorn / vite / Worker 走各自的优雅退出流程。
    for name in $SERVICES; do
        if pid_alive "$name"; then
            pid="$(pid_value "$name")"
            kill_tree "$pid" TERM
        fi
    done
    i=0
    while [ "$i" -lt 10 ]; do
        remaining=0
        for name in $SERVICES; do
            pid_alive "$name" && remaining=1
        done
        [ "$remaining" -eq 0 ] && break
        sleep 1
        i=$((i + 1))
    done
    # 超时仍未退出的，升级为 SIGKILL（同样只针对本脚本启动的进程树）。
    for name in $SERVICES; do
        if pid_alive "$name"; then
            pid="$(pid_value "$name")"
            kill_tree "$pid" KILL
        fi
        rm -f "$(pid_file "$name")"
    done
}

running_services() {
    local name found=""
    for name in $SERVICES; do
        pid_alive "$name" && found="$found $name"
    done
    info "${found# }"
}

# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------

cmd_up() {
    if [ ! -f "$ENV_FILE" ]; then
        info "错误：缺少 ${ENV_FILE}。请按 README「环境准备」创建并填写数据库、JWT、DeepSeek、Ark 配置。"
        return 1
    fi

    local running
    running="$(running_services)"
    if [ -n "$running" ]; then
        info "开发环境已在运行：$running"
        info "如需重启，先执行 make dev-down。"
        return 0
    fi

    # 清理陈旧 PID 文件（进程已退出，或 PID 被系统复用）。
    local name
    for name in $SERVICES; do
        if [ -f "$(pid_file "$name")" ] && ! pid_alive "$name"; then
            rm -f "$(pid_file "$name")"
        fi
    done

    # 端口冲突提前报错，避免启动到一半才失败。
    if port_in_use "$BACKEND_PORT"; then
        info "错误：端口 $BACKEND_PORT 已被占用（API）。请释放端口或设置 BACKEND_PORT。"
        info "  lsof -nP -iTCP:$BACKEND_PORT -sTCP:LISTEN"
        return 1
    fi
    if port_in_use "$FRONTEND_PORT"; then
        info "错误：端口 $FRONTEND_PORT 已被占用（前端）。请释放端口或设置 FRONTEND_PORT。"
        info "  lsof -nP -iTCP:$FRONTEND_PORT -sTCP:LISTEN"
        return 1
    fi
    if [ ! -x "$ROOT/frontend/node_modules/.bin/vite" ]; then
        info "错误：前端依赖未安装。请先在 frontend 目录执行 npm install。"
        return 1
    fi

    infra_up || return 1
    run_migrations || return 1

    info ""
    info "启动应用进程（日志：${LOG_DIR}）…"
    start_service api
    start_service frontend
    for name in $WORKERS; do
        start_service "$name"
    done

    info ""
    info "等待服务就绪…"
    if ! wait_http "http://127.0.0.1:$BACKEND_PORT/health" 45; then
        fail_service api
    fi
    ok_line api "http://127.0.0.1:$BACKEND_PORT/health"
    if ! wait_http "http://127.0.0.1:$FRONTEND_PORT/" 30; then
        fail_service frontend
    fi
    ok_line frontend "http://127.0.0.1:$FRONTEND_PORT"
    sleep 2
    for name in $WORKERS; do
        pid_alive "$name" || fail_service "$name"
        ok_line "$name" "PID=$(pid_value "$name")"
    done

    info ""
    info "全部服务已启动。"
    info "  前端：http://127.0.0.1:$FRONTEND_PORT"
    info "  API ：http://127.0.0.1:$BACKEND_PORT/health"
    info "按 Ctrl+C 优雅停止，或在另一个终端执行 make dev-down。"
    info ""

    # 前台驻留：Ctrl+C / 终端关闭 / 任一服务退出都会触发统一清理，避免孤儿进程。
    trap 'info ""; info "收到停止信号，正在关闭全部服务…"; dev_down_internal; exit 0' INT TERM HUP
    while :; do
        sleep 3
        for name in $SERVICES; do
            if ! pid_alive "$name"; then
                info ""
                info "错误：服务 $name 已退出，正在关闭其余服务。最近日志："
                tail_log "$name"
                dev_down_internal
                exit 1
            fi
        done
    done
}

cmd_down() {
    local running
    running="$(running_services)"
    if [ -z "$running" ]; then
        info "没有由本脚本启动的进程在运行。"
        # 清掉可能残留的陈旧 PID 文件。
        local name
        for name in $SERVICES; do
            rm -f "$(pid_file "$name")"
        done
        return 0
    fi
    info "停止应用进程：$running"
    dev_down_internal
    info "应用进程已停止。容器与数据卷保持原样（未执行 docker compose down -v）。"
    return 0
}

cmd_logs() {
    local name="${1:-}"
    if [ -n "$name" ]; then
        if [ ! -f "$LOG_DIR/$name.log" ]; then
            info "错误：没有 $name 的日志（$LOG_DIR/$name.log）。可先执行 make dev。"
            return 1
        fi
        info "跟随 $name 日志（Ctrl+C 退出，不会停止服务）…"
        tail -n 100 -F "$LOG_DIR/$name.log"
        return 0
    fi
    if ! ls "$LOG_DIR"/*.log >/dev/null 2>&1; then
        info "还没有任何日志。请先执行 make dev。"
        return 1
    fi
    info "跟随全部服务日志（Ctrl+C 退出，不会停止服务）…"
    tail -n 60 -F "$LOG_DIR"/*.log
}

cmd_status() {
    local failed=0 name code pid

    info "== 基础设施 =="
    if docker info >/dev/null 2>&1; then
        ok_line docker "daemon 运行中"
    else
        fail_line docker "daemon 未运行"
        failed=1
    fi
    if wait_for_postgres_quick; then
        ok_line postgres "pg_isready 通过"
    else
        fail_line postgres "不可用"
        failed=1
    fi
    if "${COMPOSE[@]}" exec -T redis redis-cli ping 2>/dev/null | grep -q PONG; then
        ok_line redis "PONG"
    else
        fail_line redis "不可用"
        failed=1
    fi

    info ""
    info "== 应用 =="
    code="$(http_code "http://127.0.0.1:$BACKEND_PORT/health")"
    if [ "$code" = "200" ]; then
        ok_line api "HTTP 200 http://127.0.0.1:$BACKEND_PORT/health"
    else
        fail_line api "HTTP ${code:-无响应}"
        failed=1
    fi
    code="$(http_code "http://127.0.0.1:$FRONTEND_PORT/")"
    if [ "$code" = "200" ]; then
        ok_line frontend "HTTP 200 http://127.0.0.1:$FRONTEND_PORT"
    else
        fail_line frontend "HTTP ${code:-无响应}"
        failed=1
    fi

    info ""
    info "== Worker（仅进程存活校验，业务详情见 make dev-logs）=="
    for name in $WORKERS; do
        if pid_alive "$name"; then
            pid="$(pid_value "$name")"
            ok_line "$name" "PID=$pid"
        else
            fail_line "$name" "未运行"
            failed=1
        fi
    done

    info ""
    if [ "$failed" -eq 0 ]; then
        info "整体状态：正常"
        return 0
    fi
    info "整体状态：存在异常，排查方式见 README「启动失败排查」。"
    return 1
}

# status 用的快速探测：最多等 2 秒，避免每次状态检查都长时间等待。
wait_for_postgres_quick() {
    local user db i=0
    user="$(env_get POSTGRES_USER)"
    db="$(env_get POSTGRES_DB)"
    user="${user:-postgres}"
    db="${db:-postgres}"
    while [ "$i" -lt 2 ]; do
        if "${COMPOSE[@]}" exec -T postgres pg_isready -U "$user" -d "$db" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
        i=$((i + 1))
    done
    return 1
}

usage() {
    cat <<EOF
用法：scripts/dev.sh <up|down|logs [服务名]|status>

  up            启动基础设施、迁移、API、前端与全部 Worker（前台驻留，Ctrl+C 停止）
  down          停止本脚本启动的应用进程（不停止容器、不删除数据）
  logs [服务]   查看并跟随日志；服务名可选：api / frontend / knowledge-worker /
                agent-run-worker / outbox-worker / after-sales-worker
  status        检查基础设施、API、前端与 Worker 状态
EOF
}

case "${1:-}" in
    up) cmd_up ;;
    down) cmd_down ;;
    logs) cmd_logs "${2:-}" ;;
    status) cmd_status ;;
    *)
        usage
        exit 1
        ;;
esac
