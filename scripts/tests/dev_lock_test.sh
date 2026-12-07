#!/usr/bin/env bash
# scripts/dev.sh 锁安全不变量测试（内核 flock 版）。
#
# 验证的安全不变量：
#   I1. 任意时刻只有一个实例持有锁，任何竞争者都不会移动/删除/覆盖锁；
#   I2. 持有者被 kill -9 后锁由内核立即释放，不存在「陈旧锁」与 .stale 残留；
#   I3. 持锁期间锁文件被删除并重建时，持有者立即中止，不会无锁运行；
#   I4. 旧版本目录锁：持有者已死可清理，仍存活则 fail closed。
#
# 所有竞争时序由 DEV_HOOK 屏障控制，不使用固定 sleep 猜测。

set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEV="$ROOT/scripts/dev.sh"
TMP="$(mktemp -d)"
export DEV_DIR="$TMP/dev"
export BACKEND_PORT="${TEST_BACKEND_PORT:-18000}"
export FRONTEND_PORT="${TEST_FRONTEND_PORT:-15173}"
export DEV_HOOK="$TMP/hook.sh"
export DEV_PYTHON="${DEV_PYTHON:-$ROOT/backend/.venv/bin/python}"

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

wait_any_file() {
    local first="$1"
    local second="$2"
    local timeout="${3:-10}"
    local i=0
    local limit=$((timeout * 20))
    while [ "$i" -lt "$limit" ]; do
        if [ -e "$first" ] || [ -e "$second" ]; then
            return 0
        fi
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

# 恢复 SIGINT 默认处理后再 exec，模拟真实终端下的信号语义。
start_dev_bg() {
    local out="$1"
    "$DEV_PYTHON" -c 'import os,signal,sys; signal.signal(signal.SIGINT, signal.SIG_DFL); os.execvp(sys.argv[1], sys.argv[1:])' \
        "$DEV" up >"$out" 2>&1 &
    DEV_BG_PID=$!
}

proc_lines() {
    ps -axo command= | grep -v "dev_lock_test.sh" || true
}

count_api() {
    proc_lines | grep -c "uvicorn app\.main:app .*--port ${BACKEND_PORT}" || true
}

count_workers() {
    proc_lines | grep -c "python -m app\.workers\." || true
}

app_proc_count() {
    echo $(($(count_api) + $(count_workers)))
}

lock_file_exists() { [ -f "$DEV_DIR/dev.lock" ]; }

lock_owner_pid() {
    head -n 1 "$DEV_DIR/dev.lock" 2>/dev/null | cut -d'|' -f1
}

stale_leftover_count() {
    local count=0 entry
    for entry in "$DEV_DIR"/lock "$DEV_DIR"/lock.stale.*; do
        [ -e "$entry" ] && count=$((count + 1))
    done
    echo "$count"
}

cat >"$DEV_HOOK" <<'HOOK'
#!/usr/bin/env bash
stage="${1:-}"
if [ -n "${PAUSE_STAGE:-}" ] && [ "$stage" = "$PAUSE_STAGE" ]; then
    : >"${BARRIER_FILE}"
    while [ ! -f "${RELEASE_FILE}" ]; do
        sleep 0.05
    done
fi
exit 0
HOOK
chmod +x "$DEV_HOOK"

cleanup() {
    "$DEV" down >/dev/null 2>&1 || true
    if [ "$(app_proc_count)" != "0" ]; then
        pkill -f "uvicorn app\.main:app .*--port ${BACKEND_PORT}" 2>/dev/null || true
        pkill -f "python -m app\.workers\." 2>/dev/null || true
    fi
    rm -rf "$TMP"
}
trap cleanup EXIT

if [ "$(app_proc_count)" != "0" ]; then
    echo "检测到已有 API / Worker 进程在运行，请先执行 make dev-down 再运行本测试。"
    exit 1
fi

rm -rf "$DEV_DIR"

# ---------------------------------------------------------------------------
# I1：互斥，且锁文件不会被移动/删除
# ---------------------------------------------------------------------------

test_mutual_exclusion() {
    local out="$TMP/out-excl" barrier="$TMP/b-excl" release="$TMP/r-excl"
    local pid code owner_pid

    PAUSE_STAGE="after_lock_owner_write" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        start_dev_bg "$out"
    pid=$DEV_BG_PID

    if ! wait_for_file "$barrier" 40; then
        fail "互斥：实例 A 未能持锁进入启动流程"
        kill -9 "$pid" 2>/dev/null || true
        return
    fi
    pass "互斥：实例 A 已持锁"
    assert_eq "互斥：锁是普通文件而不是目录" "$([ -f "$DEV_DIR/dev.lock" ] && echo file || echo other)" "file"

    owner_pid="$(lock_owner_pid)"
    assert_eq "互斥：锁文件记录持有者 PID" "$owner_pid" "$pid"

    "$DEV" up >"$TMP/out-excl-b" 2>&1
    code=$?
    assert_ne "互斥：第二个 up 被拒绝" "$code" 0
    assert_contains "互斥：提示另一个实例正在进行" "$TMP/out-excl-b" "正在进行"

    "$DEV" down >"$TMP/out-excl-down" 2>&1
    code=$?
    assert_ne "互斥：启动中 dev-down 被拒绝" "$code" 0
    assert_contains "互斥：dev-down 提示正在进行" "$TMP/out-excl-down" "正在进行"

    # 放行并终止 A
    : >"$release"
    kill -TERM "$pid" 2>/dev/null || true
    wait_exit "$pid" 40
    wait "$pid" 2>/dev/null || true
    assert_eq "互斥：A 退出后无应用进程" "$(app_proc_count)" 0
}

# ---------------------------------------------------------------------------
# I2：kill -9 后锁由内核释放，无 .stale 残留，第三个实例可立即获取
# ---------------------------------------------------------------------------

test_crash_recovery() {
    local out="$TMP/out-crash" barrier="$TMP/b-crash" release="$TMP/r-crash"
    local out2="$TMP/out-crash-b" barrier2="$TMP/b-crash-b" release2="$TMP/r-crash-b"
    local pid pid2

    PAUSE_STAGE="after_lock_owner_write" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        start_dev_bg "$out"
    pid=$DEV_BG_PID
    if ! wait_for_file "$barrier" 40; then
        fail "崩溃恢复：A 未能持锁"
        kill -9 "$pid" 2>/dev/null || true
        return
    fi

    kill -9 "$pid" 2>/dev/null || true
    : >"$release"
    wait_exit "$pid" 10
    pass "崩溃恢复：已 kill -9 持有者"

    # 立即让另一个实例获取锁：若锁未释放会立即失败。
    PAUSE_STAGE="after_lock_owner_write" BARRIER_FILE="$barrier2" RELEASE_FILE="$release2" \
        start_dev_bg "$out2"
    pid2=$DEV_BG_PID
    if wait_for_file "$barrier2" 20; then
        pass "崩溃恢复：kill -9 后锁被内核立即释放，新实例成功获取"
    else
        fail "崩溃恢复：锁未释放，新实例无法获取"
        tail -5 "$out2"
    fi
    assert_eq "崩溃恢复：无 .stale / 目录锁残留" "$(stale_leftover_count)" 0

    : >"$release2"
    kill -TERM "$pid2" 2>/dev/null || true
    wait_exit "$pid2" 40
    wait "$pid2" 2>/dev/null || true

    # 释放后第三个实例可立即获取（无需任何回收动作）。
    PAUSE_STAGE="after_lock_owner_write" BARRIER_FILE="$TMP/b-third" RELEASE_FILE="$TMP/r-third" \
        start_dev_bg "$TMP/out-third"
    local pid3=$DEV_BG_PID
    if wait_for_file "$TMP/b-third" 20; then
        pass "崩溃恢复：前实例正常退出后第三个实例可立即获取"
    else
        fail "崩溃恢复：第三个实例无法获取锁"
    fi
    : >"$TMP/r-third"
    kill -TERM "$pid3" 2>/dev/null || true
    wait_exit "$pid3" 30
    wait "$pid3" 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# I1（并发）：两个实例同时启动，恰好一个成功
# ---------------------------------------------------------------------------

test_simultaneous_start() {
    local round winner a_reached b_reached a b code

    for round in 1 2 3; do
        PAUSE_STAGE="after_lock_owner_write" BARRIER_FILE="$TMP/b-race-a-$round" \
            RELEASE_FILE="$TMP/r-race-a-$round" start_dev_bg "$TMP/out-race-a-$round"
        a=$DEV_BG_PID
        PAUSE_STAGE="after_lock_owner_write" BARRIER_FILE="$TMP/b-race-b-$round" \
            RELEASE_FILE="$TMP/r-race-b-$round" start_dev_bg "$TMP/out-race-b-$round"
        b=$DEV_BG_PID

        wait_any_file "$TMP/b-race-a-$round" "$TMP/b-race-b-$round" 15
        a_reached=0
        b_reached=0
        [ -e "$TMP/b-race-a-$round" ] && a_reached=1
        [ -e "$TMP/b-race-b-$round" ] && b_reached=1

        assert_eq "并发启动第 ${round} 轮：恰好一个实例获得锁" "$((a_reached + b_reached))" 1

        if [ "$a_reached" -eq 1 ]; then
            winner="$a"
            wait "$b" 2>/dev/null
            code=$?
            assert_contains "并发启动第 ${round} 轮：后到者提示正在进行" "$TMP/out-race-b-$round" "正在进行"
            : >"$TMP/r-race-a-$round"
        else
            winner="$b"
            wait "$a" 2>/dev/null
            code=$?
            assert_contains "并发启动第 ${round} 轮：后到者提示正在进行" "$TMP/out-race-a-$round" "正在进行"
            : >"$TMP/r-race-b-$round"
        fi
        assert_ne "并发启动第 ${round} 轮：失败方退出码非零" "$code" 0

        kill -TERM "$winner" 2>/dev/null || true
        wait_exit "$winner" 30
        wait "$winner" 2>/dev/null || true
    done
}

# ---------------------------------------------------------------------------
# I3：持锁期间锁文件被删除并重建 → 持有者中止
# ---------------------------------------------------------------------------

test_lock_file_replaced() {
    local out="$TMP/out-replaced" barrier="$TMP/b-replaced" release="$TMP/r-replaced"
    local pid code

    PAUSE_STAGE="after_start:api" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        start_dev_bg "$out"
    pid=$DEV_BG_PID
    if ! wait_for_file "$barrier" 60; then
        fail "锁文件重建：A 未进入启动阶段"
        kill -9 "$pid" 2>/dev/null || true
        return
    fi

    # 删除并重建锁文件：inode 变化，等同于锁已被外部替换。
    rm -f "$DEV_DIR/dev.lock"
    : >"$DEV_DIR/dev.lock"
    pass "锁文件重建：已构造 inode 变化"

    : >"$release"
    wait_exit "$pid" 60
    wait "$pid" 2>/dev/null
    code=$?
    assert_ne "锁文件重建：持有者检测到并中止" "$code" 0
    assert_contains "锁文件重建：报告启动锁丢失" "$out" "启动锁已丢失"
    assert_eq "锁文件重建：已清理本次启动的进程" "$(app_proc_count)" 0
}

# ---------------------------------------------------------------------------
# I4：旧版本目录锁迁移（存活 fail closed，已死可清理）
# ---------------------------------------------------------------------------

test_legacy_lock_migration() {
    local dead dead_start code

    # 旧目录锁的持有者已退出 → 允许清理并继续启动
    sleep 10 &
    dead=$!
    dead_start="$(ps -p "$dead" -o lstart= 2>/dev/null | sed -e 's/^ *//' -e 's/ *$//')"
    kill "$dead" 2>/dev/null || true
    wait "$dead" 2>/dev/null || true

    mkdir -p "$DEV_DIR/lock"
    printf '%s|%s\n' "$dead" "$dead_start" >"$DEV_DIR/lock/owner"
    mkdir -p "$DEV_DIR/lock.stale.999"

    PAUSE_STAGE="after_lock_owner_write" BARRIER_FILE="$TMP/b-legacy" RELEASE_FILE="$TMP/r-legacy" \
        start_dev_bg "$TMP/out-legacy"
    local pid=$DEV_BG_PID
    if wait_for_file "$TMP/b-legacy" 40; then
        pass "旧锁迁移：持有者已退出时被清理并继续启动"
    else
        fail "旧锁迁移：未能清理已失效的旧目录锁"
    fi
    assert_eq "旧锁迁移：目录锁与 .stale 全部清理" "$(stale_leftover_count)" 0
    : >"$TMP/r-legacy"
    kill -TERM "$pid" 2>/dev/null || true
    wait_exit "$pid" 30
    wait "$pid" 2>/dev/null || true

    # 旧目录锁的持有者仍存活 → fail closed
    sleep 30 &
    local live=$!
    local live_start
    live_start="$(ps -p "$live" -o lstart= 2>/dev/null | sed -e 's/^ *//' -e 's/ *$//')"
    mkdir -p "$DEV_DIR/lock"
    printf '%s|%s\n' "$live" "$live_start" >"$DEV_DIR/lock/owner"

    "$DEV" up >"$TMP/out-legacy-live" 2>&1
    code=$?
    assert_ne "旧锁迁移：旧锁仍被存活进程持有时拒绝启动" "$code" 0
    assert_contains "旧锁迁移：提示先停止旧进程" "$TMP/out-legacy-live" "仍被进程"
    assert_eq "旧锁迁移：未删除仍被持有的旧目录锁" "$([ -d "$DEV_DIR/lock" ] && echo yes || echo no)" "yes"

    kill "$live" 2>/dev/null || true
    rm -rf "$DEV_DIR/lock"
}

# ---------------------------------------------------------------------------
# 旧锁清理保护：锁失效时不得清理旧目录锁及其内容
# ---------------------------------------------------------------------------

test_legacy_cleanup_guard() {
    local barrier="$TMP/b-legacy-guard" release="$TMP/r-legacy-guard"
    local downpid code payload

    mkdir -p "$DEV_DIR/lock"
    printf '999999|stale\n' >"$DEV_DIR/lock/owner"
    printf 'keep-payload\n' >"$DEV_DIR/lock/payload.txt"

    PAUSE_STAGE="before_legacy_cleanup" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        "$DEV" down >"$TMP/out-legacy-guard" 2>&1 &
    downpid=$!
    if ! wait_for_file "$barrier" 40; then
        fail "旧锁清理保护：down 未到达旧锁清理检查点"
        kill -9 "$downpid" 2>/dev/null || true
        rm -rf "$DEV_DIR/lock"
        return
    fi

    # 在旧锁清理之前替换 flock 文件（inode 变化）
    rm -f "$DEV_DIR/dev.lock"
    : >"$DEV_DIR/dev.lock"
    : >"$release"
    wait_exit "$downpid" 40
    wait "$downpid" 2>/dev/null
    code=$?

    assert_ne "旧锁清理保护：锁失效时 down 返回非零" "$code" 0
    assert_contains "旧锁清理保护：报告锁已失效" "$TMP/out-legacy-guard" "锁已失效"
    assert_eq "旧锁清理保护：旧目录锁保留" "$([ -d "$DEV_DIR/lock" ] && echo yes || echo no)" "yes"
    assert_eq "旧锁清理保护：owner 文件保留" "$([ -f "$DEV_DIR/lock/owner" ] && echo yes || echo no)" "yes"
    payload="$(cat "$DEV_DIR/lock/payload.txt" 2>/dev/null || true)"
    assert_eq "旧锁清理保护：目录内文件内容未被修改" "$payload" "keep-payload"

    rm -rf "$DEV_DIR/lock"
}

# ---------------------------------------------------------------------------
# 启动路径旧锁清理保护：锁失效时不得清理旧锁，也不得进入 Docker / 迁移
# ---------------------------------------------------------------------------

test_up_legacy_cleanup_guard() {
    local out="$TMP/out-up-legacy-guard"
    local barrier="$TMP/b-up-legacy-guard" release="$TMP/r-up-legacy-guard"
    local pid code payload

    mkdir -p "$DEV_DIR/lock"
    printf '999999|stale\n' >"$DEV_DIR/lock/owner"
    printf 'keep-payload\n' >"$DEV_DIR/lock/payload.txt"

    PAUSE_STAGE="before_legacy_cleanup" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        start_dev_bg "$out"
    pid=$DEV_BG_PID
    if ! wait_for_file "$barrier" 40; then
        fail "启动旧锁清理保护：未到达旧锁清理检查点"
        kill -9 "$pid" 2>/dev/null || true
        rm -rf "$DEV_DIR/lock"
        return
    fi

    # 在旧锁清理之前替换 flock 文件（inode 变化）
    rm -f "$DEV_DIR/dev.lock"
    : >"$DEV_DIR/dev.lock"
    : >"$release"
    wait_exit "$pid" 40
    wait "$pid" 2>/dev/null
    code=$?

    assert_ne "启动旧锁清理保护：锁失效时启动返回非零" "$code" 0
    assert_contains "启动旧锁清理保护：报告锁已失效" "$out" "锁已失效"
    assert_eq "启动旧锁清理保护：旧目录锁保留" "$([ -d "$DEV_DIR/lock" ] && echo yes || echo no)" "yes"
    assert_eq "启动旧锁清理保护：owner 文件保留" "$([ -f "$DEV_DIR/lock/owner" ] && echo yes || echo no)" "yes"
    payload="$(cat "$DEV_DIR/lock/payload.txt" 2>/dev/null || true)"
    assert_eq "启动旧锁清理保护：目录内文件内容未被修改" "$payload" "keep-payload"

    if grep -q "启动基础设施" "$out"; then
        fail "启动旧锁清理保护：仍然执行了 docker compose 启动"
    else
        pass "启动旧锁清理保护：未执行 docker compose 启动"
    fi
    if grep -q "应用数据库迁移" "$out"; then
        fail "启动旧锁清理保护：仍然执行了 Alembic 迁移"
    else
        pass "启动旧锁清理保护：未执行 Alembic 迁移"
    fi

    rm -rf "$DEV_DIR/lock"
}

# ---------------------------------------------------------------------------
# 停止流程保护：旧锁占用 / 停止前锁失效
# ---------------------------------------------------------------------------

test_down_lifecycle_guards() {
    local out="$TMP/out-life" barrier="$TMP/b-down" release="$TMP/r-down"
    local pid code live live_start downpid

    # 启动完整环境（真实进程），后续在其上验证 down 的保护逻辑
    start_dev_bg "$out"
    pid=$DEV_BG_PID
    if ! wait_for_text "$out" "全部服务已启动" 180; then
        fail "停止保护：环境未能启动"
        tail -20 "$out"
        kill -9 "$pid" 2>/dev/null || true
        return
    fi
    pass "停止保护：环境已启动"

    # 1) 旧目录锁仍被存活进程持有 → down 必须拒绝且不停止任何服务
    sleep 30 &
    live=$!
    live_start="$(ps -p "$live" -o lstart= 2>/dev/null | sed -e 's/^ *//' -e 's/ *$//')"
    mkdir -p "$DEV_DIR/lock"
    printf '%s|%s\n' "$live" "$live_start" >"$DEV_DIR/lock/owner"

    "$DEV" down >"$TMP/out-down-legacy" 2>&1
    code=$?
    assert_ne "停止保护：旧锁被占用时 down 返回非零" "$code" 0
    assert_contains "停止保护：提示旧锁仍被进程持有" "$TMP/out-down-legacy" "仍被进程"
    assert_eq "停止保护：服务进程未被停止" "$(count_api)" 1
    assert_eq "停止保护：旧目录锁未被删除" "$([ -d "$DEV_DIR/lock" ] && echo yes || echo no)" "yes"

    kill "$live" 2>/dev/null || true
    rm -rf "$DEV_DIR/lock"

    # 2) down 执行前锁文件被删除并重建 → 不得停止任何进程
    PAUSE_STAGE="before_down_stop" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        "$DEV" down >"$TMP/out-down-replaced" 2>&1 &
    downpid=$!
    if ! wait_for_file "$barrier" 40; then
        fail "停止保护：down 未到达停止前检查点"
        kill -9 "$downpid" 2>/dev/null || true
        return
    fi
    rm -f "$DEV_DIR/dev.lock"
    : >"$DEV_DIR/dev.lock"
    : >"$release"
    wait_exit "$downpid" 40
    wait "$downpid" 2>/dev/null
    code=$?
    assert_ne "停止保护：锁文件被替换时 down 返回非零" "$code" 0
    assert_contains "停止保护：报告锁已失效" "$TMP/out-down-replaced" "锁已失效"
    assert_eq "停止保护：应用进程未被停止" "$(count_api)" 1
    assert_eq "停止保护：PID 文件仍然保留" "$([ -f "$DEV_DIR/pids/api.pid" ] && echo yes || echo no)" "yes"

    # 3) 正常停止
    "$DEV" down >"$TMP/out-down-final" 2>&1
    code=$?
    assert_eq "停止保护：正常停止返回 0" "$code" 0
    assert_eq "停止保护：停止后无应用进程" "$(app_proc_count)" 0

    wait_exit "$pid" 30
    wait "$pid" 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# 启动流程保护：infra / 迁移前锁丢失即中止
# ---------------------------------------------------------------------------

test_start_stage_guards() {
    local barrier="$TMP/b-infra" release="$TMP/r-infra" out="$TMP/out-stage-infra"
    local barrier2="$TMP/b-migrate" release2="$TMP/r-migrate" out2="$TMP/out-stage-migrate"
    local pid code

    # before_infra 之后替换锁文件 → 不得执行 docker compose 启动
    PAUSE_STAGE="before_infra" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        start_dev_bg "$out"
    pid=$DEV_BG_PID
    if ! wait_for_file "$barrier" 40; then
        fail "启动保护：未到达 infra 之前"
        kill -9 "$pid" 2>/dev/null || true
        return
    fi
    rm -f "$DEV_DIR/dev.lock"
    : >"$DEV_DIR/dev.lock"
    : >"$release"
    wait_exit "$pid" 40
    wait "$pid" 2>/dev/null
    code=$?
    assert_ne "启动保护：infra 前锁丢失时启动中止" "$code" 0
    assert_contains "启动保护：报告启动锁丢失" "$out" "启动锁已丢失"
    if grep -q "启动基础设施" "$out"; then
        fail "启动保护：仍然执行了 docker compose 启动"
    else
        pass "启动保护：未执行 docker compose 启动"
    fi

    # before_migrate 之后替换锁文件 → 不得执行 Alembic 迁移
    PAUSE_STAGE="before_migrate" BARRIER_FILE="$barrier2" RELEASE_FILE="$release2" \
        start_dev_bg "$out2"
    pid=$DEV_BG_PID
    if ! wait_for_file "$barrier2" 120; then
        fail "启动保护：未到达迁移之前"
        kill -9 "$pid" 2>/dev/null || true
        return
    fi
    rm -f "$DEV_DIR/dev.lock"
    : >"$DEV_DIR/dev.lock"
    : >"$release2"
    wait_exit "$pid" 40
    wait "$pid" 2>/dev/null
    code=$?
    assert_ne "启动保护：迁移前锁丢失时启动中止" "$code" 0
    if grep -q "应用数据库迁移" "$out2"; then
        fail "启动保护：仍然执行了 Alembic 迁移"
    else
        pass "启动保护：未执行 Alembic 迁移"
    fi
}

echo "== 锁安全不变量 =="
test_mutual_exclusion

echo
test_crash_recovery

echo
test_simultaneous_start

echo
test_lock_file_replaced

echo
test_legacy_lock_migration

echo
test_legacy_cleanup_guard

echo
test_up_legacy_cleanup_guard

echo
test_down_lifecycle_guards

echo
test_start_stage_guards

echo
echo "结果：PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ]
