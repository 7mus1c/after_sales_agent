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
# 1. up / down 共用一把目录锁（.dev/lock）：同一时间只允许一个实例执行启动或停止，
#    启动进行中再次执行 up/down 会明确提示并退出，不会重复启动或误删 PID 文件。
# 2. 锁目录记录持有者 PID 与进程启动时间；持有者已退出（含被 kill -9）时视为陈旧锁，
#    通过 mv 原子抢占后再删除，避免两个实例同时清理导致误删活锁。
# 3. 信号处理在启动流程最前安装：INT/TERM/HUP 会停止继续启动、清理本次已启动的
#    进程与子进程、删除本次 PID 文件、释放锁，并以 130/143/129 退出。
# 4. 只管理本脚本启动的进程：PID 文件记录 pid|启动时间|命令行特征，终止前二次校验，
#    避免 PID 复用导致误杀用户手工启动的进程。
# 5. 不执行 docker compose down -v，不停止容器，不删除任何数据库卷或数据。
#
# 测试钩子（仅供自动化测试使用，正常使用时不设置）：
#   DEV_HOOK=<可执行脚本>  在每个关键阶段调用 `<脚本> <stage>`，用于制造可控时序。
#   DEV_DIR=<目录>         覆盖运行产物目录（PID/日志/锁），便于测试隔离。

set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEV_DIR="${DEV_DIR:-$ROOT/.dev}"
LOG_DIR="$DEV_DIR/logs"
PID_DIR="$DEV_DIR/pids"
LOCK_DIR="$DEV_DIR/lock"
LOCK_OWNER="$LOCK_DIR/owner"
ENV_FILE="$ROOT/.env"
COMPOSE_FILE="$ROOT/docker/docker-compose.yml"
COMPOSE=(docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE")

# 服务顺序：基础设施 → API → 前端 → Worker。
SERVICES="api frontend knowledge-worker agent-run-worker outbox-worker after-sales-worker"
WORKERS="knowledge-worker agent-run-worker outbox-worker after-sales-worker"

BACKEND_PORT="${BACKEND_PORT:-8000}"
FRONTEND_PORT="${FRONTEND_PORT:-5173}"

# 运行时状态（不是环境变量，供 trap 与清理逻辑共享）。
LOCK_HELD=0
LOCK_HOLDER=""
LOCK_FAIL_REASON=""
LOCK_INODE=""
LOCK_START=""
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
# 互斥锁
#
# 所有权判定只信任 owner 文件（pid|进程启动时间）与锁目录 inode：
# - owner 缺失或损坏：一律 fail closed，绝不删除，因为可能是另一个实例
#   刚 mkdir、尚未写入 owner 的瞬间；
# - owner 存在且进程已退出 / 启动时间不匹配：判定陈旧，用 mv 原子抢占后删除；
# - 释放锁：先校验所有权，再原子移走并二次校验，避免「检查后被替换」的竞态。
# ---------------------------------------------------------------------------

# 目录 inode：用于确认锁目录是否仍是本实例创建的那一个。
file_inode() {
    [ -e "$1" ] || return 1
    stat -f %i "$1" 2>/dev/null || stat -c %i "$1" 2>/dev/null || return 1
}

# 解析 owner 文件，输出 "pid|start"；缺失、为空或格式损坏时返回非零。
lock_owner_parse() {
    local owner="${1:-$LOCK_OWNER}" line pid start
    [ -s "$owner" ] || return 1
    line="$(head -n 1 "$owner" 2>/dev/null || true)"
    pid="${line%%|*}"
    start="${line#*|}"
    [ "$start" != "$line" ] || return 1
    case "$pid" in
        ''|*[!0-9]*) return 1 ;;
    esac
    [ -n "$start" ] || return 1
    printf '%s|%s\n' "$pid" "$start"
}

# owner 文件内容是否与预期一致（用于陈旧锁移动后的二次校验）。
lock_owner_matches() {
    local owner="${1:-}" expected="${2:-}" actual
    [ -n "$owner" ] && [ -n "$expected" ] || return 1
    actual="$(lock_owner_parse "$owner")" || return 1
    [ "$actual" = "$expected" ] || return 1
    return 0
}

# 锁持有者是否仍然存活（PID 与启动时间双重校验，避免 PID 复用误判）。
lock_owner_alive() {
    local parsed pid start current
    parsed="$(lock_owner_parse)" || return 1
    pid="${parsed%%|*}"
    start="${parsed#*|}"
    kill -0 "$pid" 2>/dev/null || return 1
    current="$(proc_start "$pid")"
    [ -n "$current" ] || return 1
    [ "$current" = "$start" ] || return 1
    return 0
}

# 锁持有者是否已确定失效（进程不存在，或 PID 已被复用为其他启动时间的进程）。
lock_owner_stale() {
    local parsed pid start current
    parsed="$(lock_owner_parse)" || return 1
    pid="${parsed%%|*}"
    start="${parsed#*|}"
    if ! kill -0 "$pid" 2>/dev/null; then
        return 0
    fi
    current="$(proc_start "$pid")"
    [ -n "$current" ] || return 0
    [ "$current" != "$start" ] || return 1
    return 0
}

# owner 是否明确属于当前实例。
lock_owner_owned_by_me() {
    local owner="${1:-$LOCK_OWNER}" parsed pid start
    parsed="$(lock_owner_parse "$owner")" || return 1
    pid="${parsed%%|*}"
    start="${parsed#*|}"
    [ "$pid" = "$$" ] || return 1
    [ -n "${LOCK_START:-}" ] || return 1
    [ "$start" = "$LOCK_START" ] || return 1
    return 0
}

# 当前实例是否仍然有效持有锁（owner 属于自己且目录 inode 未被替换）。
lock_owned_by_me() {
    [ "${LOCK_HELD:-0}" = "1" ] || return 1
    lock_owner_owned_by_me || return 1
    local inode
    inode="$(file_inode "$LOCK_DIR")" || return 1
    [ -n "${LOCK_INODE:-}" ] || return 1
    [ "$inode" = "$LOCK_INODE" ] || return 1
    return 0
}

# 获取锁；失败时 LOCK_FAIL_REASON 为 busy（持有者存活）或 uncertain（所有权不明）。
acquire_lock() {
    local attempts=0 waited stale stale_owner="" stale_inode=""
    while [ "$attempts" -lt 3 ]; do
        if mkdir "$LOCK_DIR" 2>/dev/null; then
            LOCK_INODE="$(file_inode "$LOCK_DIR" || true)"
            LOCK_START="$(proc_start $$)"
            # mkdir 成功即视为持有：即使随后写 owner 失败或收到信号，
            # release_lock 也能通过 inode 回收这个尚未初始化的目录。
            LOCK_HELD=1
            # 测试钩子：此时 owner 尚未写入，用于验证竞争者不会抢占空 owner 的锁。
            run_hook after_lock_mkdir
            # owner 写入失败（目录被外部移走等）必须中止，不能当作获取成功继续启动。
            if ! printf '%s|%s\n' "$$" "$LOCK_START" >"$LOCK_OWNER" 2>/dev/null; then
                info "错误：写入锁 owner 失败（${LOCK_OWNER}），本次获取锁中止。"
                LOCK_FAIL_REASON="uncertain"
                release_lock
                return 1
            fi
            # 写入后再确认一次：目录可能在初始化期间被外部移走或替换。
            if ! lock_owned_by_me; then
                info "错误：锁在初始化期间被替换，本次获取锁中止。"
                LOCK_FAIL_REASON="uncertain"
                release_lock
                return 1
            fi
            return 0
        fi

        # 对方可能刚 mkdir、尚未写入 owner：先给足落盘时间再判断。
        waited=0
        while [ "$waited" -lt 60 ] && [ ! -s "$LOCK_OWNER" ]; do
            sleep 0.05
            waited=$((waited + 1))
        done

        if lock_owner_alive; then
            LOCK_HOLDER="$(cut -d'|' -f1 "$LOCK_OWNER" 2>/dev/null || true)"
            LOCK_FAIL_REASON="busy"
            return 1
        fi
        if lock_owner_stale; then
            # 判定陈旧的瞬间记录 owner 内容与目录身份，移动后必须再次比对：
            # 若移动到的已经不是那个旧锁（例如另一个竞争者已回收并重建新锁），
            # 只能放回，绝不能删除。
            stale_owner="$(lock_owner_parse || true)"
            stale_inode="$(file_inode "$LOCK_DIR" || true)"
            # 测试钩子：验证两个竞争者同时回收陈旧锁时的二次校验。
            run_hook before_stale_reclaim
            stale="$LOCK_DIR.stale.$$"
            rm -rf "$stale" 2>/dev/null || true
            if mv "$LOCK_DIR" "$stale" 2>/dev/null; then
                if [ -n "$stale_owner" ] && [ -n "$stale_inode" ] &&
                    lock_owner_matches "$stale/owner" "$stale_owner" &&
                    [ "$(file_inode "$stale" || true)" = "$stale_inode" ]; then
                    rm -rf "$stale"
                elif [ ! -e "$LOCK_DIR" ]; then
                    # 不是预期的旧锁：放回，绝不删除。
                    mv "$stale" "$LOCK_DIR" 2>/dev/null ||
                        info "警告：无法归还锁目录，已保留在 ${stale}，请人工检查。"
                else
                    # 原路径已被其他实例重建：保留移动出来的锁，不覆盖、不删除。
                    info "警告：锁目录已被其他实例重建，旧锁保留在 ${stale}，请人工检查。"
                fi
            fi
            attempts=$((attempts + 1))
            continue
        fi

        # owner 缺失或损坏：所有权不确定，fail closed，绝不删除。
        LOCK_HOLDER="unknown"
        LOCK_FAIL_REASON="uncertain"
        return 1
    done
    LOCK_HOLDER="unknown"
    LOCK_FAIL_REASON="busy"
    return 1
}

# 只释放明确属于自己的锁；所有权不确定时保持原状（fail closed）。
release_lock() {
    [ "${LOCK_HELD:-0}" = "1" ] || return 0
    LOCK_HELD=0
    local grab="$LOCK_DIR.release.$$" moved

    # 1. owner 明确属于本实例：原子移走后二次校验，消除检查与删除之间的竞态。
    if lock_owner_owned_by_me; then
        rm -rf "$grab" 2>/dev/null || true
        if mv "$LOCK_DIR" "$grab" 2>/dev/null; then
            if lock_owner_owned_by_me "$grab/owner"; then
                rm -rf "$grab"
            elif [ ! -e "$LOCK_DIR" ]; then
                # 移走的内容已不属于本实例：放回，绝不删除。
                mv "$grab" "$LOCK_DIR" 2>/dev/null ||
                    info "警告：无法归还锁目录，已保留在 ${grab}，请人工检查。"
            else
                # 原路径已被其他实例重建：保留移出的锁，不覆盖、不删除。
                info "警告：锁目录已被其他实例重建，旧锁保留在 ${grab}，请人工检查。"
            fi
        fi
        return 0
    fi

    # 2. owner 缺失：只有确认目录仍是本实例 mkdir 出的那个（inode 一致）时，
    #    才回收这个尚未完成初始化的空锁目录；若已被别人重建，则不触碰。
    if [ ! -e "$LOCK_OWNER" ] && [ -n "${LOCK_INODE:-}" ]; then
        moved="$(file_inode "$LOCK_DIR" || true)"
        if [ -n "$moved" ] && [ "$moved" = "$LOCK_INODE" ]; then
            rmdir "$LOCK_DIR" 2>/dev/null || true
        fi
    fi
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

    (cd "$cwd" && eval "exec $cmd") >>"$log" 2>&1 &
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
    info "错误：启动锁已丢失（可能被外部删除或被其他实例替换），已中止后续启动。"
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

    if ! acquire_lock; then
        if [ "${LOCK_FAIL_REASON:-}" = "uncertain" ]; then
            info "检测到无法确认所有权的锁：${LOCK_DIR}"
            info "owner 文件缺失或损坏，可能正被另一个实例创建，本次不做任何操作。"
            info "请稍后重试；如确认没有 make dev 进程在运行，可手动执行：rm -rf ${LOCK_DIR}"
        else
            info "检测到另一个开发环境操作正在进行（PID ${LOCK_HOLDER:-未知}），本次启动已取消。"
            info "如需停止运行中的环境，请先执行 make dev-down；若该进程已不存在，可直接重试。"
        fi
        return 1
    fi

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

    # 六个进程都不存活：清理陈旧 PID 文件后继续（此时没有有效 PID 会被覆盖）。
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
    if [ ! -x "$ROOT/frontend/node_modules/.bin/vite" ]; then
        info "错误：前端依赖未安装。请先在 frontend 目录执行 npm install。"
        release_lock
        return 1
    fi

    run_hook before_infra
    if ! infra_up; then
        fail_start
        return 1
    fi
    run_hook before_migrate
    if ! run_migrations; then
        fail_start
        return 1
    fi

    info ""
    info "启动应用进程（日志：${LOG_DIR}）…"
    for name in api frontend $WORKERS; do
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

    # 启动完成，释放启动锁，让 dev-down 可以在运行态执行。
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
    if ! acquire_lock; then
        if [ "${LOCK_FAIL_REASON:-}" = "uncertain" ]; then
            info "检测到无法确认所有权的锁：${LOCK_DIR}"
            info "为避免删除可能正在创建的锁，本次停止命令未做任何操作。"
            info "请稍后重试；如确认没有 make dev 进程在运行，可手动执行：rm -rf ${LOCK_DIR}"
        else
            info "另一个开发环境操作正在进行（PID ${LOCK_HOLDER:-未知}），本次停止命令未做任何操作。"
            info "如果它正在启动，请等待其完成后再停止；如果它已结束，可直接重试。"
        fi
        return 1
    fi
    # 停止过程中被中断也要释放锁，避免留下陈旧锁。
    trap 'release_lock; exit 130' INT
    trap 'release_lock; exit 143' TERM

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
