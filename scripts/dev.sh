#!/usr/bin/env bash
# 统一开发环境管理脚本。
#
# 子命令：
#   up       启动基础设施（PostgreSQL + pgvector / Redis）+ 迁移 + API + 前端 + 全部 Worker
#   down     停止本脚本启动的应用进程（不动容器、不动数据）
#   logs     查看或跟随各服务日志（参数：服务名）
#   status   检查基础设施、API、前端与各 Worker 的运行状态
#
# 并发与生命周期：
# 1. up / down 共用一把内核文件锁（fcntl.flock，锁文件 .dev/dev.lock）：
#    同一时间只允许一个实例执行启动或停止，其余实例立即失败并提示持有者。
# 2. 锁由内核维护、与持有进程绑定：进程正常退出、被信号终止、甚至 kill -9，
#    锁都会被内核立即释放。因此不存在「陈旧锁」，脚本里也没有任何回收/归还
#    动作，不会创建、移动、重命名或删除锁，竞争者之间不存在路径竞争。
# 3. 锁文件只用于记录持有者信息（pid|启动时间）与诊断；持锁期间若锁文件被
#    删除并重建，持有者会通过 inode 比对发现并立即中止，不会在无锁状态下运行。
# 4. 信号处理在启动流程最前安装：INT/TERM/HUP 会停止继续启动、清理本次已启动
#    的进程与子进程、删除本次 PID 文件，并以 130/143/129 退出。
# 5. 只管理本脚本启动的进程：PID 文件记录 pid|启动时间|命令行特征，终止前二次
#    校验，避免 PID 复用导致误杀用户手工启动的进程。
# 6. 不执行 docker compose down -v，不停止容器，不删除任何数据库卷或数据。
#
# 测试钩子（仅供自动化测试使用，正常使用时不设置）：
#   DEV_HOOK=<可执行脚本>  在每个关键阶段调用 `<脚本> <stage>`，用于制造可控时序。
#   DEV_DIR=<目录>         覆盖运行产物目录（PID/日志/锁），便于测试隔离。
#   DEV_PYTHON=<解释器>    指定用于获取 flock 的 Python（默认 .venv 或 python3）。

set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEV_DIR="${DEV_DIR:-$ROOT/.dev}"
LOG_DIR="$DEV_DIR/logs"
PID_DIR="$DEV_DIR/pids"
LOCK_FILE="$DEV_DIR/dev.lock"
# 旧版本（b28c3d9 及之前）使用目录锁，这里仅用于迁移清理，新机制不再使用。
LEGACY_LOCK_DIR="$DEV_DIR/lock"
ENV_FILE="$ROOT/.env"
COMPOSE_FILE="$ROOT/docker/docker-compose.yml"
COMPOSE=(docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE")

# 服务顺序：基础设施 → API → 前端 → MCP 物流服务 → Worker。
SERVICES="api frontend mcp-logistics-server knowledge-worker agent-run-worker outbox-worker after-sales-worker"
WORKERS="knowledge-worker agent-run-worker outbox-worker after-sales-worker"

BACKEND_PORT="${BACKEND_PORT:-8000}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"

# 运行时状态。
STARTED_SERVICES=""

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

# 读取进程启动时间，用于识别 PID 复用。
proc_start() {
    ps -p "$1" -o lstart= 2>/dev/null | sed -e 's/^ *//' -e 's/ *$//'
}

# 文件 inode：用于确认锁文件是否仍是本次持锁的那个。
file_inode() {
    [ -e "$1" ] || return 1
    stat -f %i "$1" 2>/dev/null || stat -c %i "$1" 2>/dev/null || return 1
}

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
        mcp-logistics-server) info ".venv/bin/python -m app.mcp" ;;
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
        mcp-logistics-server) info "app.mcp" ;;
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
    current="$(proc_start "$pid")"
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

# 测试钩子：只有设置了可执行的 DEV_HOOK 才会调用，正常使用无任何影响。
run_hook() {
    if [ -n "${DEV_HOOK:-}" ] && [ -x "${DEV_HOOK}" ]; then
        "$DEV_HOOK" "$1" >/dev/null 2>&1 || true
    fi
}

# ---------------------------------------------------------------------------
# 互斥锁（内核 flock）
#
# 不使用目录锁，也不存在「抢占 / 回收 / 归还」：
# - 互斥由 fcntl.flock 提供，锁与持有进程绑定，进程退出（含 kill -9）由内核释放；
# - 竞争者从不移动、删除或重命名锁文件，因此任何时序下都无法破坏别人已持有的锁；
# - owner 信息只是诊断数据，损坏或缺失都不会触发任何删除操作；
# - 持锁期间锁文件被删除/重建（inode 变化）时，持有者立即中止，避免无锁运行。
# ---------------------------------------------------------------------------

# 当前实例是否仍持有有效锁：fd 可用且锁文件未被删除/重建。
lock_owned_by_me() {
    [ -n "${DEV_LOCK_FD:-}" ] || return 1
    # fd 已关闭时重定向失败，说明锁已被释放。
    if ! : >&"$DEV_LOCK_FD" 2>/dev/null; then
        return 1
    fi
    local inode
    inode="$(file_inode "$LOCK_FILE" || true)"
    [ -n "$inode" ] || return 1
    [ "$inode" = "${DEV_LOCK_INODE:-}" ] || return 1
    return 0
}

# 写入持有者信息；失败必须中止，不能当作获取成功。
write_lock_owner() {
    [ -n "${DEV_LOCK_FD:-}" ] || return 1
    if ! printf '%s|%s\n' "$$" "$(proc_start $$)" >&"$DEV_LOCK_FD" 2>/dev/null; then
        return 1
    fi
    return 0
}

# 释放锁：关闭 fd，内核立即释放 flock。
release_lock() {
    [ -n "${DEV_LOCK_FD:-}" ] || return 0
    eval "exec ${DEV_LOCK_FD}>&-" 2>/dev/null || true
    unset DEV_LOCK_FD
    unset DEV_LOCK_INODE
    return 0
}

# 清理旧版本遗留的目录锁与 .stale 残留；旧目录锁仍被存活进程持有时 fail closed。
cleanup_legacy_lock_dir() {
    local leftover
    if [ -d "$LEGACY_LOCK_DIR" ]; then
        if [ -s "$LEGACY_LOCK_DIR/owner" ]; then
            local owner pid
            owner="$(head -n 1 "$LEGACY_LOCK_DIR/owner" 2>/dev/null || true)"
            pid="${owner%%|*}"
            if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
                info "检测到旧版本的目录锁仍被进程 ${pid} 持有，请先停止该进程后再继续。"
                return 1
            fi
        fi
        info "清理旧版本遗留的目录锁：${LEGACY_LOCK_DIR}"
        rm -rf "$LEGACY_LOCK_DIR"
    fi
    for leftover in "$DEV_DIR"/lock.stale.*; do
        [ -e "$leftover" ] && rm -rf "$leftover"
    done
    return 0
}

# ---------------------------------------------------------------------------
# 进程管理
# ---------------------------------------------------------------------------

start_service() {
    local name="$1" cwd cmd log pid start
    cwd="$(service_cwd "$name")"
    cmd="$(service_cmd "$name")"
    log="$LOG_DIR/$name.log"
    : >"$log"

    # 在子 shell 中先关闭锁 fd 再 exec：flock 是「打开文件描述」级别的锁，
    # 若被 long-running 的子进程继承，父进程释放后锁仍会被子进程占着。
    (
        if [ -n "${DEV_LOCK_FD:-}" ]; then
            eval "exec ${DEV_LOCK_FD}>&-"
        fi
        cd "$cwd" && eval "exec $cmd"
    ) >>"$log" 2>&1 &
    pid=$!
    sleep 0.3
    start="$(proc_start "$pid")"
    printf '%s|%s|%s\n' "$pid" "$start" "$(service_sig "$name")" >"$(pid_file "$name")"
    printf '  %-18s PID=%-7s 已启动\n' "$name" "$pid"
}

tail_log() {
    tail -n 40 "$LOG_DIR/$1.log" 2>/dev/null || true
}

# 停止本次启动过程中已经拉起的服务（用于信号、启动失败、服务提前退出）。
# 只处理 STARTED_SERVICES 中记录的进程，绝不触碰其他实例或用户手动启动的进程。
cleanup_started() {
    local name pid i remaining
    [ -n "$STARTED_SERVICES" ] || return 0
    for name in $STARTED_SERVICES; do
        if pid_alive "$name"; then
            pid="$(pid_value "$name")"
            kill_tree "$pid" TERM
        fi
    done
    i=0
    while [ "$i" -lt 10 ]; do
        remaining=0
        for name in $STARTED_SERVICES; do
            pid_alive "$name" && remaining=1
        done
        [ "$remaining" -eq 0 ] && break
        sleep 1
        i=$((i + 1))
    done
    for name in $STARTED_SERVICES; do
        if pid_alive "$name"; then
            pid="$(pid_value "$name")"
            kill_tree "$pid" KILL
        fi
        rm -f "$(pid_file "$name")"
    done
    STARTED_SERVICES=""
}

# 停止当前环境的全部应用进程（dev-down 使用，锁已被当前实例持有）。
dev_down_internal() {
    local name pid i remaining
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

# 统一失败出口：清理本次启动的进程并释放锁。
fail_start() {
    info "正在清理本次已启动的进程…"
    cleanup_started
    release_lock
}

# 启动过程中确认锁仍属于自己；一旦丢失立即中止，避免在无锁状态下继续拉起服务。
ensure_lock_owned() {
    if lock_owned_by_me; then
        return 0
    fi
    info "错误：启动锁已丢失（锁文件被删除或重建），已中止后续启动。"
    fail_start
    return 1
}

# 信号处理：停止后续启动、清理本次进程、释放锁，并按信号语义返回退出码。
on_signal() {
    local signal="$1" code="$2"
    trap - INT TERM HUP
    info ""
    info "收到 ${signal}，正在停止本次启动/运行的服务…"
    cleanup_started
    release_lock
    exit "$code"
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
    run_hook before_wait_postgres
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
# 子命令
# ---------------------------------------------------------------------------

cmd_up() {
    # 信号处理必须在任何启动动作之前安装：启动过程中被打断也要完整清理。
    trap 'on_signal INT 130' INT
    trap 'on_signal TERM 143' TERM
    trap 'on_signal HUP 129' HUP

    if [ ! -f "$ENV_FILE" ]; then
        info "错误：缺少 ${ENV_FILE}。请按 README「环境准备」创建并填写数据库、JWT、DeepSeek、Ark 配置。"
        return 1
    fi

    # 入口包装已经用 flock 拿到独占锁；这里只确认持有关系仍然有效。
    if ! lock_owned_by_me; then
        info "错误：未能获取开发环境锁（${LOCK_FILE}），本次启动已取消。"
        return 1
    fi
    # 清理旧锁属于副作用操作：执行前必须再次确认锁仍有效，失效则不做任何清理。
    run_hook before_legacy_cleanup
    if ! lock_owned_by_me; then
        info "错误：锁已失效（锁文件被删除或重建），已中止，未清理旧锁。"
        release_lock
        return 1
    fi
    if ! cleanup_legacy_lock_dir; then
        release_lock
        return 1
    fi
    if ! write_lock_owner; then
        info "错误：写入锁持有者信息失败（${LOCK_FILE}），本次启动已取消。"
        release_lock
        return 1
    fi
    run_hook after_lock_owner_write

    # 环境完整性检查：进程存活数量决定「已运行 / 不完整 / 未运行」。
    local name alive=0 total=0 missing=""
    for name in $SERVICES; do
        total=$((total + 1))
        if pid_alive "$name"; then
            alive=$((alive + 1))
        else
            missing="$missing $name"
        fi
    done

    if [ "$alive" -eq "$total" ]; then
        info "开发环境已在运行：$(running_services)"
        release_lock
        return 0
    fi
    if [ "$alive" -gt 0 ]; then
        info "检测到不完整的开发环境：${alive}/${total} 个进程存活，缺失：${missing# }"
        info "为避免覆盖仍在运行进程的 PID 文件，本次未做任何启动或清理。"
        info "请先执行 make dev-down 统一停止，再执行 make dev。"
        release_lock
        return 1
    fi

    # 七个进程都不存活：清理陈旧 PID 文件后继续（此时没有有效 PID 会被覆盖）。
    ensure_lock_owned || return 1
    for name in $SERVICES; do
        rm -f "$(pid_file "$name")"
    done

    # 端口冲突提前报错，避免启动到一半才失败。
    if port_in_use "$BACKEND_PORT"; then
        info "错误：端口 $BACKEND_PORT 已被占用（API）。请释放端口或设置 BACKEND_PORT。"
        info "  lsof -nP -iTCP:$BACKEND_PORT -sTCP:LISTEN"
        release_lock
        return 1
    fi
    if port_in_use "$FRONTEND_PORT"; then
        info "错误：端口 $FRONTEND_PORT 已被占用（前端）。请释放端口或设置 FRONTEND_PORT。"
        info "  lsof -nP -iTCP:$FRONTEND_PORT -sTCP:LISTEN"
        release_lock
        return 1
    fi
    local mcp_port
    mcp_port="${MCP_LOGISTICS_PORT:-$(env_get MCP_LOGISTICS_PORT)}"
    mcp_port="${mcp_port:-8100}"
    if port_in_use "$mcp_port"; then
        info "错误：端口 $mcp_port 已被占用（MCP 物流服务）。请释放端口或设置 MCP_LOGISTICS_PORT。"
        info "  lsof -nP -iTCP:$mcp_port -sTCP:LISTEN"
        release_lock
        return 1
    fi
    if [ ! -x "$ROOT/frontend/node_modules/.bin/vite" ]; then
        info "错误：前端依赖未安装。请先在 frontend 目录执行 npm install。"
        release_lock
        return 1
    fi

    run_hook before_infra
    ensure_lock_owned || return 1
    if ! infra_up; then
        fail_start
        return 1
    fi
    run_hook before_migrate
    ensure_lock_owned || return 1
    if ! run_migrations; then
        fail_start
        return 1
    fi

    info ""
    info "启动应用进程（日志：${LOG_DIR}）…"
    for name in api frontend mcp-logistics-server $WORKERS; do
        ensure_lock_owned || return 1
        run_hook "before_start:$name"
        start_service "$name"
        STARTED_SERVICES="$STARTED_SERVICES $name"
        run_hook "after_start:$name"
    done

    info ""
    info "等待服务就绪…"
    ensure_lock_owned || return 1
    # 先看进程是否还活着：若已退出（例如启动即崩溃），无需再等健康检查超时。
    if ! pid_alive api; then
        info ""
        info "错误：api 进程已退出，最近日志（${LOG_DIR}/api.log）："
        tail_log api
        fail_start
        return 1
    fi
    if ! wait_http "http://127.0.0.1:$BACKEND_PORT/health" 45; then
        info ""
        info "错误：api 启动失败，最近日志（${LOG_DIR}/api.log）："
        tail_log api
        fail_start
        return 1
    fi
    ok_line api "http://127.0.0.1:$BACKEND_PORT/health"
    if ! pid_alive frontend; then
        info ""
        info "错误：frontend 进程已退出，最近日志（${LOG_DIR}/frontend.log）："
        tail_log frontend
        fail_start
        return 1
    fi
    if ! wait_http "http://127.0.0.1:$FRONTEND_PORT/" 30; then
        info ""
        info "错误：frontend 启动失败，最近日志（${LOG_DIR}/frontend.log）："
        tail_log frontend
        fail_start
        return 1
    fi
    ok_line frontend "http://127.0.0.1:$FRONTEND_PORT"
    if ! pid_alive mcp-logistics-server; then
        info ""
        info "错误：mcp-logistics-server 启动失败（通常缺少 MCP_INTERNAL_TOKEN_SECRET），最近日志（${LOG_DIR}/mcp-logistics-server.log）："
        tail_log mcp-logistics-server
        fail_start
        return 1
    fi
    if ! wait_http "http://127.0.0.1:${mcp_port}/health" 30; then
        info ""
        info "错误：mcp-logistics-server 健康检查失败，最近日志（${LOG_DIR}/mcp-logistics-server.log）："
        tail_log mcp-logistics-server
        fail_start
        return 1
    fi
    ok_line mcp-logistics-server "http://127.0.0.1:${mcp_port}/health"
    sleep 2
    for name in $WORKERS; do
        if ! pid_alive "$name"; then
            info ""
            info "错误：${name} 启动失败，最近日志（${LOG_DIR}/${name}.log）："
            tail_log "$name"
            fail_start
            return 1
        fi
        ok_line "$name" "PID=$(pid_value "$name")"
    done

    info ""
    info "全部服务已启动。"
    info "  前端：http://127.0.0.1:$FRONTEND_PORT"
    info "  API ：http://127.0.0.1:$BACKEND_PORT/health"
    info "按 Ctrl+C 优雅停止，或在另一个终端执行 make dev-down。"
    info ""

    # 启动完成，释放锁，让 dev-down 可以在运行态执行。
    release_lock
    run_hook after_all_started

    # 前台驻留：任一服务退出都会触发统一清理，避免孤儿进程。
    while :; do
        sleep 3
        for name in $SERVICES; do
            if ! pid_alive "$name"; then
                info ""
                info "错误：服务 ${name} 已退出，正在关闭其余服务。最近日志："
                tail_log "$name"
                cleanup_started
                return 1
            fi
        done
    done
}

cmd_down() {
    if ! lock_owned_by_me; then
        info "错误：未能获取开发环境锁（${LOCK_FILE}），本次停止命令未做任何操作。"
        return 1
    fi
    # 停止过程中被中断也要释放锁（进程退出时内核也会释放）。
    trap 'release_lock; exit 130' INT
    trap 'release_lock; exit 143' TERM

    # 旧锁清理属于副作用操作：执行前确认锁仍有效，失效则不做任何清理。
    run_hook before_legacy_cleanup
    if ! lock_owned_by_me; then
        info "错误：锁已失效（锁文件被删除或重建），已中止，未清理旧锁。"
        release_lock
        return 1
    fi

    # 旧目录锁迁移失败（仍被存活进程持有）时立即中止：不停止任何服务，也不动旧锁。
    if ! cleanup_legacy_lock_dir; then
        info "错误：旧版本目录锁仍被占用，本次停止命令未做任何操作。"
        release_lock
        return 1
    fi

    # 停止任何进程之前再次确认锁仍然有效（锁文件被删除/重建时不得继续）。
    run_hook before_down_stop
    if ! lock_owned_by_me; then
        info "错误：停止前锁已失效（锁文件被删除或重建），已中止，未停止任何进程。"
        release_lock
        return 1
    fi

    local running
    running="$(running_services)"
    if [ -z "$running" ]; then
        local name
        for name in $SERVICES; do
            rm -f "$(pid_file "$name")"
        done
        release_lock
        info "没有由本脚本启动的进程在运行。"
        return 0
    fi
    info "停止应用进程：$running"
    dev_down_internal
    release_lock
    info "应用进程已停止。容器与数据卷保持原样（未执行 docker compose down -v）。"
    return 0
}

cmd_logs() {
    local name="${1:-}"
    if [ -n "$name" ]; then
        if [ ! -f "$LOG_DIR/$name.log" ]; then
            info "错误：没有 ${name} 的日志（${LOG_DIR}/${name}.log）。可先执行 make dev。"
            return 1
        fi
        info "跟随 ${name} 日志（Ctrl+C 退出，不会停止服务）…"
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

    local mcp_port
    mcp_port="${MCP_LOGISTICS_PORT:-$(env_get MCP_LOGISTICS_PORT)}"
    mcp_port="${mcp_port:-8100}"
    code="$(http_code "http://127.0.0.1:$mcp_port/health")"
    if [ "$code" = "200" ]; then
        ok_line mcp-logistics-server "HTTP 200 http://127.0.0.1:$mcp_port/health"
    else
        fail_line mcp-logistics-server "HTTP ${code:-无响应}"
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

usage() {
    cat <<EOF
用法：scripts/dev.sh <up|down|logs [服务名]|status>

  up            启动基础设施、迁移、API、前端与全部 Worker（前台驻留，Ctrl+C 停止）
  down          停止本脚本启动的应用进程（不停止容器、不删除数据）
  logs [服务]   查看并跟随日志；服务名可选：api / frontend /
                mcp-logistics-server / knowledge-worker /
                agent-run-worker / outbox-worker / after-sales-worker
  status        检查基础设施、API、前端与 Worker 状态
EOF
}

# up / down 需要互斥：先用 Python 获取内核 flock，再 exec 本脚本继续执行。
# fd 会被脚本继承，脚本关闭 fd 即释放锁；进程异常退出时由内核自动释放。
case "${1:-}" in
    up|down)
        if [ -z "${DEV_LOCK_FD:-}" ]; then
            DEV_PY="${DEV_PYTHON:-}"
            if [ -z "$DEV_PY" ]; then
                if [ -x "$ROOT/backend/.venv/bin/python" ]; then
                    DEV_PY="$ROOT/backend/.venv/bin/python"
                else
                    DEV_PY="$(command -v python3 2>/dev/null || true)"
                fi
            fi
            if [ -z "$DEV_PY" ]; then
                printf '错误：需要 python3 获取开发环境锁，请安装 Python 3 或先在 backend 执行 uv sync。\n' >&2
                exit 1
            fi
            export DEV_LOCK_FILE="$LOCK_FILE"
            exec "$DEV_PY" -c '
import fcntl, os, sys

lock = os.environ["DEV_LOCK_FILE"]
fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o644)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    # 已被其他实例持有：读取持有者信息用于提示，不修改锁文件。
    try:
        owner = os.pread(fd, 4096, 0).decode("utf-8", "replace").splitlines()[0]
    except Exception:
        owner = ""
    if owner:
        print("另一个开发环境操作正在进行（持有者：" + owner + "），本次操作已取消。")
    else:
        print("另一个开发环境操作正在进行，本次操作已取消。")
    sys.exit(1)

# 拿到独占锁后清空旧内容，后续由 shell 写入本次持有者信息。
os.ftruncate(fd, 0)
os.set_inheritable(fd, True)
os.environ["DEV_LOCK_FD"] = str(fd)
os.environ["DEV_LOCK_INODE"] = str(os.fstat(fd).st_ino)
os.execvp(sys.argv[1], sys.argv[1:])
' "$0" "$@"
        fi
        ;;
esac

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
