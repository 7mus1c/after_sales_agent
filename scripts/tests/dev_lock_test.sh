#!/usr/bin/env bash
# scripts/dev.sh 锁生命周期回归测试。
#
# 覆盖：
# 1. 实例 A 创建锁目录后暂停、尚未写入 owner 时，竞争者 B 不能抢占；
# 2. owner 缺失时，竞争者 fail closed，不删除锁目录；
# 3. A 释放锁时，B 已创建新锁（尚未写 owner），A 不能删除 B 的锁目录；
# 4. 陈旧锁（owner 进程已退出）仍能被安全回收；
# 5. 启动实例检测到锁丢失时立即中止并清理。
#
# 时序使用 DEV_HOOK 屏障控制，不使用固定 sleep 猜测竞态。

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
    local py="python3"
    [ -x "$py" ] || py="$ROOT/backend/.venv/bin/python"
    "$py" -c 'import os,signal,sys; signal.signal(signal.SIGINT, signal.SIG_DFL); os.execvp(sys.argv[1], sys.argv[1:])' \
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

lock_exists() { [ -e "$DEV_DIR/lock" ]; }
owner_exists() { [ -e "$DEV_DIR/lock/owner" ]; }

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
# 1. mkdir 之后、写 owner 之前：竞争者不能抢占
# ---------------------------------------------------------------------------

test_empty_owner_window() {
    local out="$TMP/out-empty-owner" barrier="$TMP/b-empty" release="$TMP/r-empty"
    local pid code i=0

    PAUSE_STAGE="after_lock_mkdir" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        start_dev_bg "$out"
    pid=$DEV_BG_PID

    if ! wait_for_file "$barrier" 30; then
        fail "空 owner 窗口：实例 A 未到达 mkdir 之后"
        kill -9 "$pid" 2>/dev/null || true
        return
    fi
    if lock_exists && ! owner_exists; then
        pass "空 owner 窗口：A 已创建锁目录且尚未写入 owner"
    else
        fail "空 owner 窗口：未构造出预期中间状态"
    fi

    "$DEV" up >"$TMP/out-empty-owner-b" 2>&1
    code=$?
    assert_ne "空 owner 窗口：竞争者获取锁失败" "$code" 0
    assert_contains "空 owner 窗口：提示所有权不明" "$TMP/out-empty-owner-b" "无法确认所有权"
    if lock_exists && ! owner_exists; then
        pass "空 owner 窗口：未删除 A 的锁目录"
    else
        fail "空 owner 窗口：A 的锁目录被破坏"
    fi

    # 放行 A：它应继续写入 owner 并进入启动流程。
    : >"$release"
    if wait_for_file "$DEV_DIR/lock/owner" 20; then
        pass "空 owner 窗口：A 恢复后写入 owner"
    else
        fail "空 owner 窗口：A 未能写入 owner"
    fi

    kill -TERM "$pid" 2>/dev/null || true
    wait_exit "$pid" 40
    wait "$pid" 2>/dev/null || true
    i=0
    while [ "$i" -lt 40 ] && lock_exists; do
        sleep 0.25
        i=$((i + 1))
    done
    assert_eq "空 owner 窗口：A 退出后锁被释放" "$(lock_exists && echo yes || echo no)" "no"
}

# ---------------------------------------------------------------------------
# 2. owner 缺失：竞争者 fail closed，不删除锁目录
# ---------------------------------------------------------------------------

test_missing_owner_fail_closed() {
    local code
    mkdir -p "$DEV_DIR/lock"

    "$DEV" up >"$TMP/out-missing-owner" 2>&1
    code=$?
    assert_ne "owner 缺失：竞争者返回非零" "$code" 0
    assert_contains "owner 缺失：提示所有权不明" "$TMP/out-missing-owner" "无法确认所有权"
    assert_eq "owner 缺失：锁目录未被删除" "$(lock_exists && echo yes || echo no)" "yes"
    assert_eq "owner 缺失：未写入任何 owner" "$(owner_exists && echo yes || echo no)" "no"

    rm -rf "$DEV_DIR/lock"
}

# ---------------------------------------------------------------------------
# 3. A 释放锁时 B 已创建新锁（尚未写 owner）：A 不能删除 B 的锁目录
# ---------------------------------------------------------------------------

test_release_must_not_remove_new_lock() {
    local out="$TMP/out-release-race" barrier="$TMP/b-release" release="$TMP/r-release"
    local pid code

    PAUSE_STAGE="after_start:api" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        start_dev_bg "$out"
    pid=$DEV_BG_PID

    if ! wait_for_file "$barrier" 60; then
        fail "释放竞态：实例 A 未到达 API 启动之后"
        kill -9 "$pid" 2>/dev/null || true
        return
    fi

    # 模拟：A 的锁被外部删除，另一个实例 B 已 mkdir 但尚未写 owner。
    rm -rf "$DEV_DIR/lock"
    mkdir -p "$DEV_DIR/lock"
    pass "释放竞态：已构造「A 的锁被删除、B 的空锁存在」状态"

    : >"$release"
    wait_exit "$pid" 60
    wait "$pid" 2>/dev/null
    code=$?
    assert_ne "释放竞态：A 检测到锁丢失并中止" "$code" 0
    assert_contains "释放竞态：报告锁已丢失" "$out" "启动锁已丢失"
    assert_eq "释放竞态：A 未删除 B 的锁目录" "$(lock_exists && echo yes || echo no)" "yes"
    assert_eq "释放竞态：B 的锁目录仍无 owner" "$(owner_exists && echo yes || echo no)" "no"
    assert_eq "释放竞态：A 已清理本次启动的进程" "$(app_proc_count)" 0

    rm -rf "$DEV_DIR/lock"
}

# ---------------------------------------------------------------------------
# 4. 陈旧锁（owner 进程已退出）仍能被安全回收
# ---------------------------------------------------------------------------

test_stale_lock_reclaimed() {
    local out="$TMP/out-stale" barrier="$TMP/b-stale" release="$TMP/r-stale"
    local pid dead dead_start owner_pid i=0

    sleep 10 &
    dead=$!
    dead_start="$(ps -p "$dead" -o lstart= 2>/dev/null | sed -e 's/^ *//' -e 's/ *$//')"
    kill "$dead" 2>/dev/null || true
    wait "$dead" 2>/dev/null || true

    mkdir -p "$DEV_DIR/lock"
    printf '%s|%s\n' "$dead" "$dead_start" >"$DEV_DIR/lock/owner"

    PAUSE_STAGE="before_wait_postgres" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        start_dev_bg "$out"
    pid=$DEV_BG_PID

    if ! wait_for_file "$barrier" 60; then
        fail "陈旧锁：实例 A 未能接管锁"
        kill -9 "$pid" 2>/dev/null || true
        return
    fi
    owner_pid="$(cut -d'|' -f1 "$DEV_DIR/lock/owner" 2>/dev/null || true)"
    assert_eq "陈旧锁：被本实例接管" "$owner_pid" "$pid"

    kill -TERM "$pid" 2>/dev/null || true
    # 放行钩子，让脚本从当前阶段返回并执行信号清理。
    : >"$release"
    wait_exit "$pid" 40
    wait "$pid" 2>/dev/null || true
    i=0
    while [ "$i" -lt 40 ] && lock_exists; do
        sleep 0.25
        i=$((i + 1))
    done
    assert_eq "陈旧锁：本实例退出后锁被释放" "$(lock_exists && echo yes || echo no)" "no"
}

# ---------------------------------------------------------------------------
# 5. 两个竞争者同时回收陈旧锁：后到者不得误删已重建的新锁
# ---------------------------------------------------------------------------

test_stale_reclaim_race() {
    local out="$TMP/out-stale-race" barrier="$TMP/b-stale-race" release="$TMP/r-stale-race"
    local pid dead dead_start holder holder_start owner_pid code

    # 旧锁的持有者（已退出）
    sleep 10 &
    dead=$!
    dead_start="$(ps -p "$dead" -o lstart= 2>/dev/null | sed -e 's/^ *//' -e 's/ *$//')"
    kill "$dead" 2>/dev/null || true
    wait "$dead" 2>/dev/null || true

    # 新锁的持有者（存活），模拟另一个竞争者已经完成回收并建立新锁
    sleep 30 &
    holder=$!
    holder_start="$(ps -p "$holder" -o lstart= 2>/dev/null | sed -e 's/^ *//' -e 's/ *$//')"

    mkdir -p "$DEV_DIR/lock"
    printf '%s|%s\n' "$dead" "$dead_start" >"$DEV_DIR/lock/owner"

    # A 判定陈旧后暂停在移动之前
    PAUSE_STAGE="before_stale_reclaim" BARRIER_FILE="$barrier" RELEASE_FILE="$release" \
        start_dev_bg "$out"
    pid=$DEV_BG_PID

    if ! wait_for_file "$barrier" 40; then
        fail "回收竞态：实例 A 未到达陈旧锁回收点"
        kill -9 "$pid" 2>/dev/null || true
        kill "$holder" 2>/dev/null || true
        return
    fi
    pass "回收竞态：A 已判定旧锁陈旧并暂停在移动之前"

    # 竞争者完成回收并建立新锁（owner 指向存活进程）
    rm -rf "$DEV_DIR/lock"
    mkdir -p "$DEV_DIR/lock"
    printf '%s|%s\n' "$holder" "$holder_start" >"$DEV_DIR/lock/owner"

    # 放行 A：它的 mv 会移走新锁，但二次校验必须发现身份不符并放回
    : >"$release"
    wait_exit "$pid" 40
    wait "$pid" 2>/dev/null
    code=$?

    assert_ne "回收竞态：A 因锁已被占用而失败" "$code" 0
    assert_eq "回收竞态：新锁目录仍然存在" "$(lock_exists && echo yes || echo no)" "yes"
    owner_pid="$(cut -d'|' -f1 "$DEV_DIR/lock/owner" 2>/dev/null || true)"
    assert_eq "回收竞态：新锁 owner 未被替换" "$owner_pid" "$holder"
    assert_contains "回收竞态：A 报告锁被占用" "$out" "正在进行"

    kill "$holder" 2>/dev/null || true
    rm -rf "$DEV_DIR/lock"
}

echo "== 锁生命周期 =="
test_empty_owner_window

echo
test_missing_owner_fail_closed

echo
test_release_must_not_remove_new_lock

echo
test_stale_lock_reclaimed

echo
test_stale_reclaim_race

echo
echo "结果：PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ]
