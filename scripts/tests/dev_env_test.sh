#!/usr/bin/env bash
# scripts/dev.sh 的真实进程回归测试。
#
# 特点：
# - 使用真实子进程（uvicorn / vite / 4 个 Worker），不 mock shell 函数；
# - 通过 DEV_HOOK 在指定阶段插入屏障文件，确定性编排「启动中」的时序，
#   不使用固定 sleep 制造竞态；
# - 使用独立的 DEV_DIR 与非默认端口，避免干扰日常开发环境；
# - 覆盖并发启动、并发停止、启动阶段信号、服务失败清理、外部进程与数据卷安全。
#
# 运行前请确保没有其他开发环境在运行（否则 Worker 进程无法区分）。

set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEV="$ROOT/scripts/dev.sh"
TMP="$(mktemp -d)"
export DEV_DIR="$TMP/dev"
export BACKEND_PORT="${TEST_BACKEND_PORT:-18000}"
export FRONTEND_PORT="${TEST_FRONTEND_PORT:-15173}"
export DEV_HOOK="$TMP/hook.sh"

PASS=0
FAIL=0

pass() { PASS=$((PASS + 1)); printf 'PASS  %s\n' "$1"; }
fail() { FAIL=$((FAIL + 1)); printf 'FAIL  %s\n' "$1"; }

assert_eq() {
    if [ "$2" = "$3" ]; then
        pass "$1"
    else
        fail "$1 (expected=$3 actual=$2)"
    fi
}

assert_ne() {
    if [ "$2" != "$3" ]; then
        pass "$1"
    else
        fail "$1 (unexpected value=$2)"
    fi
}

assert_contains() {
    if grep -q -- "$3" "$2" 2>/dev/null; then
        pass "$1"
    else
        fail "$1 (missing text: $3)"
    fi
}

wait_for_file() {
    local file="$1"
    local timeout="${2:-30}"
    local i=0
    local limit=$((timeout * 20))
    while [ "$i" -lt "$limit" ]; do
        [ -e "$file" ] && return 0
        sleep 0.05
        i=$((i + 1))
    done
    return 1
}

wait_for_text() {
    local file="$1"
    local pattern="$2"
    local timeout="${3:-60}"
    local i=0
    local limit=$((timeout * 10))
    while [ "$i" -lt "$limit" ]; do
        grep -q -- "$pattern" "$file" 2>/dev/null && return 0
        sleep 0.1
        i=$((i + 1))
    done
    return 1
}

# 后台启动 dev.sh，并恢复 SIGINT 的默认处理。
# 非交互 shell 会为后台作业把 SIGINT 设为忽略，脚本内的 trap 将无法捕获；
# 这里用 python 先恢复 SIG_DFL 再 exec，模拟真实终端下 Ctrl+C 的信号语义。
start_dev_bg() {
    local out="$1"
    local py="python3"
    [ -x "$py" ] || py="$ROOT/backend/.venv/bin/python"
    "$py" -c 'import os,signal,sys; signal.signal(signal.SIGINT, signal.SIG_DFL); os.execvp(sys.argv[1], sys.argv[1:])' \
        "$DEV" up >"$out" 2>&1 &
    DEV_BG_PID=$!
}

# 等待进程退出，最多 timeout 秒；超时则强制终止，避免测试挂起。
wait_exit() {
    local pid="$1"
    local timeout="${2:-30}"
    local i=0
    local limit=$((timeout * 4))
    while [ "$i" -lt "$limit" ] && kill -0 "$pid" 2>/dev/null; do
        sleep 0.25
        i=$((i + 1))
    done
    if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null || true
    fi
}

# 排除测试脚本自身命令行，避免 pgrep/grep 计数把自己算进去。
proc_lines() {
    ps -axo command= | grep -v "dev_env_test.sh" || true
}

count_api() {
    proc_lines | grep -c "uvicorn app\.main:app .*--port ${BACKEND_PORT}" || true
}

count_frontend() {
    proc_lines | grep -c "node_modules/\.bin/vite .*--port ${FRONTEND_PORT}" || true
}

count_workers() {
    proc_lines | grep -c "python -m app\.workers\." || true
}

app_proc_count() {
    echo $(($(count_api) + $(count_frontend) + $(count_workers)))
}

pid_file_count() {
    ls "$DEV_DIR/pids" 2>/dev/null | wc -l | tr -d ' '
}

lock_exists() { [ -e "$DEV_DIR/lock" ]; }

# 创建测试钩子：在 PAUSE_STAGE 处写屏障并等待放行；在 KILL_STAGE 处 kill -9 前端。
cat >"$DEV_HOOK" <<'HOOK'
#!/usr/bin/env bash
stage="${1:-}"
if [ -n "${PAUSE_STAGE:-}" ] && [ "$stage" = "$PAUSE_STAGE" ]; then
    : >"${BARRIER_FILE}"
    while [ ! -f "${RELEASE_FILE}" ]; do
        sleep 0.05
    done
fi
if [ -n "${KILL_STAGE:-}" ] && [ "$stage" = "$KILL_STAGE" ]; then
    pid="$(cut -d'|' -f1 "${DEV_DIR}/pids/frontend.pid" 2>/dev/null || true)"
    [ -n "$pid" ] && kill -9 "$pid" 2>/dev/null || true
fi
exit 0
HOOK
chmod +x "$DEV_HOOK"

cleanup() {
    "$DEV" down >/dev/null 2>&1 || true
    # 兜底：只清理测试端口与 Worker，避免影响其他环境。
    if [ "$(app_proc_count)" != "0" ]; then
        pkill -f "uvicorn app\.main:app .*--port ${BACKEND_PORT}" 2>/dev/null || true
        pkill -f "node_modules/\.bin/vite .*--port ${FRONTEND_PORT}" 2>/dev/null || true
        pkill -f "python -m app\.workers\." 2>/dev/null || true
    fi
    rm -rf "$TMP"
}
trap cleanup EXIT

# ---------------------------------------------------------------------------
# 0. 前置条件
# ---------------------------------------------------------------------------

if [ "$(app_proc_count)" != "0" ]; then
    echo "检测到已有 API / 前端 / Worker 进程在运行，请先执行 make dev-down 再运行本测试。"
    exit 1
fi

rm -rf "$DEV_DIR"

# ---------------------------------------------------------------------------
# 1. 并发启动 + 并发停止 + 生命周期（含场景 1/2/8/9/10）
# ---------------------------------------------------------------------------

test_concurrent_and_lifecycle() {
    local out="$TMP/out-lifecycle" barrier="$TMP/barrier-life" release="$TMP/release-life"
    local devpid second code

    PAUSE_STAGE="after_start:api" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        start_dev_bg "$out"
    devpid=$DEV_BG_PID

    if ! wait_for_file "$barrier" 60; then
        fail "生命周期：第一个实例未到达 API 启动阶段"
        tail -20 "$out"
        kill -9 "$devpid" 2>/dev/null || true
        return
    fi
    pass "第一个实例进入启动流程（API 已拉起，前端尚未启动）"

    # 场景 1：并发执行 make dev
    "$DEV" up >"$TMP/out-second-up" 2>&1
    second=$?
    assert_ne "并发启动：第二个实例被拒绝" "$second" 0
    assert_contains "并发启动：提示已有实例" "$TMP/out-second-up" "正在进行"
    assert_eq "并发启动：未产生重复 API 进程" "$(count_api)" 1

    # 场景 2：并发执行 make dev-down（启动尚未完成）
    "$DEV" down >"$TMP/out-second-down" 2>&1
    second=$?
    assert_ne "并发停止：启动中 dev-down 被拒绝" "$second" 0
    assert_contains "并发停止：提示操作进行中" "$TMP/out-second-down" "正在进行"
    assert_eq "并发停止：未终止已启动的 API" "$(count_api)" 1
    if [ -f "$DEV_DIR/pids/api.pid" ]; then
        pass "并发停止：未被启动实例覆盖 PID 文件"
    else
        fail "并发停止：PID 文件被误删"
    fi

    # 放行第一个实例，等它完成启动。
    : >"$release"
    if ! wait_for_text "$out" "全部服务已启动" 90; then
        fail "生命周期：第一个实例未能完成启动"
        tail -30 "$out"
        return
    fi
    pass "第一个实例完成全部服务启动"

    # 场景 9：外部无关进程
    sleep 300 &
    local external=$!

    # 场景 8：重复启动
    "$DEV" up >"$TMP/out-repeat" 2>&1
    code=$?
    assert_eq "重复启动：返回 0" "$code" 0
    assert_contains "重复启动：提示已在运行" "$TMP/out-repeat" "已在运行"

    # 状态检查（真实 HTTP + 进程校验）
    "$DEV" status >"$TMP/out-status" 2>&1
    code=$?
    assert_eq "状态检查：全部正常" "$code" 0

    # 场景 8：正常停止
    "$DEV" down >"$TMP/out-down" 2>&1
    code=$?
    assert_eq "正常停止：返回 0" "$code" 0
    sleep 1
    assert_eq "正常停止：无应用进程残留" "$(app_proc_count)" 0
    assert_eq "正常停止：PID 文件已清理" "$(pid_file_count)" 0
    assert_eq "正常停止：锁已释放" "$(lock_exists && echo yes || echo no)" "no"

    if kill -0 "$external" 2>/dev/null; then
        pass "外部无关进程未被误杀"
    else
        fail "外部无关进程被误杀"
    fi
    kill "$external" 2>/dev/null || true

    # 场景 10：容器与数据卷不受影响
    if docker volume ls 2>/dev/null | grep -q "docker_postgres_data"; then
        pass "PostgreSQL 数据卷保留"
    else
        fail "PostgreSQL 数据卷丢失"
    fi
    if docker ps --format '{{.Names}}' 2>/dev/null | grep -q "postgres"; then
        pass "PostgreSQL 容器仍在运行（未被停止）"
    else
        fail "PostgreSQL 容器被停止"
    fi

    # 前台驻留实例会在服务被外部停止后自行退出。
    sleep 2
    if kill -0 "$devpid" 2>/dev/null; then
        kill -TERM "$devpid" 2>/dev/null || true
    fi
    wait_exit "$devpid" 15
    wait "$devpid" 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# 2. 启动阶段信号（场景 3/4/5/6）
# ---------------------------------------------------------------------------

# 参数：阶段名、信号名、期望退出码、描述
test_signal_during_stage() {
    local stage="$1" signal="$2" expected="$3" label="$4"
    local out="$TMP/out-sig-${expected}-${stage//[:.]/_}"
    local barrier="$TMP/barrier-${stage//[:.]/_}" release="$TMP/release-${stage//[:.]/_}"
    local pid actual i

    PAUSE_STAGE="$stage" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        start_dev_bg "$out"
    pid=$DEV_BG_PID

    if ! wait_for_file "$barrier" 90; then
        fail "${label}：未到达阶段 $stage"
        tail -20 "$out"
        kill -9 "$pid" 2>/dev/null || true
        return
    fi

    kill -"$signal" "$pid"
    # 放行钩子，让脚本从当前阶段返回并执行信号清理。
    : >"$release"
    wait_exit "$pid" 30
    wait "$pid" 2>/dev/null
    actual=$?
    assert_eq "${label}：退出码符合信号语义" "$actual" "$expected"

    i=0
    while [ "$i" -lt 50 ] && [ "$(app_proc_count)" != "0" ]; do
        sleep 0.2
        i=$((i + 1))
    done
    assert_eq "${label}：无应用孤儿进程" "$(app_proc_count)" 0
    assert_eq "${label}：PID 文件已清理" "$(pid_file_count)" 0
    assert_eq "${label}：锁已释放" "$(lock_exists && echo yes || echo no)" "no"
}

# ---------------------------------------------------------------------------
# 3. 服务启动失败（场景 7）
# ---------------------------------------------------------------------------

test_service_failure_cleanup() {
    local out="$TMP/out-fail" code

    KILL_STAGE="after_start:frontend" "$DEV" up >"$out" 2>&1
    code=$?
    assert_eq "服务失败：返回非零" "$code" 1
    assert_contains "服务失败：报告具体服务" "$out" "frontend"
    assert_eq "服务失败：此前启动的进程全部退出" "$(app_proc_count)" 0
    assert_eq "服务失败：PID 文件已清理" "$(pid_file_count)" 0
    assert_eq "服务失败：锁已释放" "$(lock_exists && echo yes || echo no)" "no"
}

# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------

echo "== 并发启动与生命周期 =="
test_concurrent_and_lifecycle

echo
echo "== 启动阶段信号 =="
test_signal_during_stage "before_wait_postgres" "INT" 130 "Docker 等待阶段 SIGINT"
test_signal_during_stage "before_migrate" "INT" 130 "数据库迁移阶段 SIGINT"
test_signal_during_stage "after_start:api" "INT" 130 "API 已启动、前端未启动时 SIGINT"
test_signal_during_stage "before_start:knowledge-worker" "TERM" 143 "Worker 启动过程中 SIGTERM"

echo
echo "== 服务启动失败 =="
test_service_failure_cleanup

echo
echo "结果：PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ]
