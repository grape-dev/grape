#!/usr/bin/env bash
# grape-worker-watchdog.sh — Grape worker 看门狗（Issue #4438 仓库受控版）
#
# 背景（Issue #4438，example-worker-001 生产事故）：旧版 /usr/local/bin 脚本在
# worker 启动窗口（实测 14–16s，内存压力下更久）把「启动中」误判为 wedged，
# 47 分钟自激重启 37 次、nginx 502 共 18,267 次。四处叠加缺陷与本版修复：
#   ① 无启动宽限：tcp 探活必然把启动期计为失败
#      → 引入 grace（默认 90s）：宽限期内探活失败只记 "starting (grace)"，
#        不计数、不重启。grace 基准 = max(单元 ActiveEnterTimestamp, last_restart_ts)，
#        覆盖 watchdog 重启、systemd 自愈、人工 restart 三种启动来源。
#   ② fail_count 失败分支不归零：首轮抬过阈值后每轮从 4 起跳（日志 consecutive=4/3）
#      → 发出 restart 后立即写 0（保留探活成功归零）。
#   ③ 重启后 sleep 5 立即二启：打断正在初始化的进程
#      → 重启后轮询 /api/ping（最长 READY_TIMEOUT=120s，2s 步进）等就绪；
#        就绪即整轮复位；未就绪才进入下一轮（受退避约束）。
#   ④ 无退避/熔断：systemd 无限拉起、全程无告警
#      → 连续重启轮次按指数退避（默认 "5 30 120 600"，第 4 轮即熔断，600 为 rounds>4
#        时的封顶）；默认 4 轮仍不恢复 → 熔断：停止重启、
#        grape_watchdog_giveup_total 递增并触发 critical 告警
#        （deploy/alerts.yml::GrapeWorkerWatchdogGiveup）。探活成功后状态自动复位、
#        恢复保护；看门狗自身 unit 为 Restart=on-failure（仅看门狗异常退出才拉起）。
#
# 指标（node_exporter textfile 采集；SRE 在部署阶段把本文件挂进 textfile 目录）：
#   $STATE_DIR/watchdog.prom
#     restarts_total{unit=…}                 看门狗发起的 restart 累计次数（生产既有名）
#     grape_watchdog_giveup_total{unit=…}   熔断 giveup 累计次数
#     grape_worker_unit_nrestarts_total{unit=…}
#       `systemctl show -p NRestarts` 导出的单元总重启数——**已包含看门狗发起的
#       restart** 与 systemd Restart=always 自愈重启，因此验收「总重启」直接用它，
#       不再与 restarts_total 相加（相加会重复计看门狗那部分）。
#     grape_watchdog_probe_timestamp_seconds{unit=…}
#       每个探活周期写入的存活心跳（看门狗 hang 但未 exit 时可观测）
#     grape_unit_nrestarts_total{unit=…,role=…}
#       四角色单元（grape@{mgmt,event,worker,insight}.service）的 systemd NRestarts，
#       Issue #4567「业务进程死亡」P1 判据源，独立于业务 /metrics scrape。
#       systemctl 瞬态失败时沿用 $STATE_DIR/nrestarts.<unit> 的上一有效值，
#       无历史则不输出该样本，绝不写 0（避免 3→0→3 被 increase() 误判为重启）。
#
# 状态目录 fail-closed（QA 复审 Required）：启动即探测 $STATE_DIR / PROM 目录可写，
# 不可写直接 `exit 1`（unit Restart=on-failure 会拉起并经 journal 暴露）；运行期
# write_num 失败同样 exit 1。旧版 fail-open 会让 fail_count 恒读 0 → 永不重启且不告警。
#
# 状态文件（$STATE_DIR，默认 /var/lib/grape/watchdog）：
#   fail_count        连续探活失败计数（restart 后立即归零）
#   rounds            未恢复的连续重启轮次（>= GIVEUP_ROUNDS 即熔断开启）
#   last_restart_ts   最近一次 restart 的 epoch 秒（grace 基准之一；首启缺失时初始化为
#                     当前时刻，保证第一次探活也有宽限基准）
#   restarts_total / giveup_total   指标计数持久化
#   giveup_last_log   熔断态日志节流时间戳（避免每 20s 刷 journal）
#
# 可调参数（环境变量覆盖，watchdog unit 经 /etc/grape/grape.env 注入）：
#   GRAPE_WATCHDOG_UNIT           探活/重启的 systemd 单元（默认 grape@worker.service）
#   GRAPE_WATCHDOG_HOST/PORT      探活地址（默认 127.0.0.1:38083，仓库事实源；
#                                 旧单机 8083 部署如 example-master-004 需覆写 PORT=8083，
#                                 安装器会校验其与 worker 端口一致，不一致直接失败）
#   GRAPE_WATCHDOG_PING_PATH      就绪探活路径（默认 /api/ping）
#   GRAPE_WATCHDOG_INTERVAL        探活周期秒（默认 20）
#   GRAPE_WATCHDOG_THRESHOLD       升级重启的连续失败阈值（默认 3）
#   GRAPE_WATCHDOG_GRACE           启动宽限秒（默认 90）
#   GRAPE_WATCHDOG_READY_TIMEOUT   重启后就绪轮询上限秒（默认 120）
#   GRAPE_WATCHDOG_GIVEUP_ROUNDS   熔断轮数（默认 4）
#   GRAPE_WATCHDOG_BACKOFF         退避序列（默认 "5 30 120 600"，600 为封顶）
#   GRAPE_WATCHDOG_GIVEUP_LOG_INTERVAL 熔断态重复日志间隔秒（默认 300）
#   GRAPE_WATCHDOG_STATE_DIR       状态目录（默认 /var/lib/grape/watchdog）
#   GRAPE_WATCHDOG_LOG_FILE        追加日志文件（默认空 = 仅 journal）
#   GRAPE_WATCHDOG_NRESTARTS_UNITS 导出 NRestarts 的单元清单（空格分隔；默认四角色
#                                 grape@{mgmt,event,worker,insight}.service）
#   GRAPE_WATCHDOG_SYSTEMCTL_TIMEOUT 单次 systemctl show 超时秒（默认 3）
#
# 测试：tests/deploy/test_issue_4438_worker_watchdog.py 以 PATH shim 假体驱动本脚本
# 的 cycle() 状态机；main_loop 以 BASH_SOURCE 守卫，支持 source 复用。
set -uo pipefail

num_or() { # num_or <value> <default>：非正整数回落默认值
    case "$1" in '' | *[!0-9]*) echo "$2" ;; *) echo "$1" ;; esac
}

UNIT="${GRAPE_WATCHDOG_UNIT:-grape@worker.service}"
HOST="${GRAPE_WATCHDOG_HOST:-127.0.0.1}"
PORT="${GRAPE_WATCHDOG_PORT:-38083}"
HOST_LABEL="${GRAPE_WATCHDOG_HOST_LABEL:-$(hostname 2>/dev/null || echo unknown)}"
PING_PATH="${GRAPE_WATCHDOG_PING_PATH:-/api/ping}"
PROBE_INTERVAL="$(num_or "${GRAPE_WATCHDOG_INTERVAL:-20}" 20)"
TCP_TIMEOUT="$(num_or "${GRAPE_WATCHDOG_TCP_TIMEOUT:-3}" 3)"
HTTP_TIMEOUT="$(num_or "${GRAPE_WATCHDOG_HTTP_TIMEOUT:-5}" 5)"
SYSTEMCTL_TIMEOUT="$(num_or "${GRAPE_WATCHDOG_SYSTEMCTL_TIMEOUT:-3}" 3)"
THRESHOLD="$(num_or "${GRAPE_WATCHDOG_THRESHOLD:-3}" 3)"
SHARED_EVAL_AT=$(( THRESHOLD - 1 )); [ "$SHARED_EVAL_AT" -lt 1 ] && SHARED_EVAL_AT=1 || true
GRACE="$(num_or "${GRAPE_WATCHDOG_GRACE:-90}" 90)"
READY_TIMEOUT="$(num_or "${GRAPE_WATCHDOG_READY_TIMEOUT:-120}" 120)"
GIVEUP_ROUNDS="$(num_or "${GRAPE_WATCHDOG_GIVEUP_ROUNDS:-4}" 4)"
GIVEUP_LOG_INTERVAL="$(num_or "${GRAPE_WATCHDOG_GIVEUP_LOG_INTERVAL:-300}" 300)"
BACKOFF="${GRAPE_WATCHDOG_BACKOFF:-5 30 120 600}"
JITTER="$(num_or "${GRAPE_WATCHDOG_JITTER:-60}" 60)"
PEERS="${GRAPE_WATCHDOG_PEERS:-}"
DB_PROBE_CMD="${GRAPE_WATCHDOG_DB_PROBE_CMD:-}"
DB_PROBE_TIMEOUT="$(num_or "${GRAPE_WATCHDOG_DB_PROBE_TIMEOUT:-5}" 5)"
STATE_DIR="${GRAPE_WATCHDOG_STATE_DIR:-/var/lib/grape/watchdog}"
PROM_FILE="${GRAPE_WATCHDOG_PROM_FILE:-$STATE_DIR/watchdog.prom}"
LOG_FILE="${GRAPE_WATCHDOG_LOG_FILE:-}"
NRESTARTS_UNITS="${GRAPE_WATCHDOG_NRESTARTS_UNITS:-grape@mgmt.service grape@event.service grape@worker.service grape@insight.service}"

CNT_FILE="$STATE_DIR/fail_count"
ROUNDS_FILE="$STATE_DIR/rounds"
RST_TS_FILE="$STATE_DIR/last_restart_ts"
RESTARTS_FILE="$STATE_DIR/restarts_total"
GIVEUPS_FILE="$STATE_DIR/giveup_total"
GIVEUP_LOG_FILE="$STATE_DIR/giveup_last_log"
PROBE_OK_FILE="$STATE_DIR/probe_ok"
PENDING_RESTART_FILE="$STATE_DIR/pending_restart"

log() { # log <LEVEL> <message...>：stdout（→journal）+ 可选 LOG_FILE
    local level="$1"; shift
    local line
    line="$(date '+%F %T') ${level}  $*"
    echo "$line"
    if [ -n "$LOG_FILE" ]; then
        echo "$line" >>"$LOG_FILE" 2>/dev/null || true
    fi
}

read_num() { # read_num <file>：读正整数，缺文件/非法回落 0
    local v
    v="$(cat -- "$1" 2>/dev/null)" || v=""
    case "$v" in '' | *[!0-9]*) echo 0 ;; *) echo "$v" ;; esac
}

NRESTARTS_VALUE=""

read_unit_nrestarts() {
    local unit="${1:-$UNIT}" cache="$STATE_DIR/nrestarts.${1:-$UNIT}" n
    n="$(timeout "$SYSTEMCTL_TIMEOUT" systemctl show "$unit" -p NRestarts --value 2>/dev/null | head -n1)"
    case "$n" in
        '' | *[!0-9]*) ;;
        *)
            write_num "$cache" "$n"
            NRESTARTS_VALUE="$n"
            return 0
            ;;
    esac
    n="$(cat -- "$cache" 2>/dev/null || true)"
    case "$n" in
        '' | *[!0-9]*) return 1 ;;
        *)
            NRESTARTS_VALUE="$n"
            return 0
            ;;
    esac
}

write_num() { # write_num <file> <value>：state 不可写 → fail-closed（旧版 fail-open）
    local tmp="$1.tmp.$$"
    if ! printf '%s\n' "$2" >"$tmp" 2>/dev/null || ! mv "$tmp" "$1" 2>/dev/null; then
        rm -f "$tmp" 2>/dev/null || true
        log ERROR "STATE_DIR not writable: failed to persist $1 - watchdog state would fail open, exiting"
        exit 1
    fi
}

bump() { # bump <file>：计数 +1
    write_num "$1" "$(( $(read_num "$1") + 1 ))"
}

normalize_reason() {
    case "$1" in
        tcp-fail) echo "probe_tcp_fail" ;;
        http-timeout | http-noreply) echo "probe_timeout" ;;
        http-error:*) echo "probe_http_error" ;;
        *) echo "probe_other" ;;
    esac
}

wd_restart_count() {
    read_num "$STATE_DIR/wd_restarts_$1_$2"
}

settle_pending_restart() {
    local restored="$1" reason
    [ -s "$PENDING_RESTART_FILE" ] || return 0
    reason="$(cat -- "$PENDING_RESTART_FILE" 2>/dev/null || true)"
    case "$reason" in
        probe_tcp_fail | probe_timeout | probe_http_error | probe_other) ;;
        *) reason="probe_other" ;;
    esac
    rm -f "$PENDING_RESTART_FILE" 2>/dev/null || true
    bump "$STATE_DIR/wd_restarts_${reason}_${restored}"
    write_prom || true
}

ensure_state_dir() { # 启动期可写探测：不可写直接失败，避免「看似在跑但保护完全失效」
    local probe prom_dir
    if ! mkdir -p "$STATE_DIR" 2>/dev/null; then
        log ERROR "STATE_DIR $STATE_DIR is not creatable/writable - refusing to run fail-open (Issue #4438)"
        exit 1
    fi
    probe="$STATE_DIR/.write_probe.$$"
    if ! ( : >"$probe" ) 2>/dev/null; then
        log ERROR "STATE_DIR $STATE_DIR is not writable - refusing to run fail-open (Issue #4438)"
        exit 1
    fi
    rm -f "$probe" 2>/dev/null || true
    prom_dir="$(dirname "$PROM_FILE")"
    if ! mkdir -p "$prom_dir" 2>/dev/null; then
        log ERROR "PROM_FILE dir $prom_dir is not creatable/writable - refusing to run without metrics (Issue #4438)"
        exit 1
    fi
    probe="$prom_dir/.prom_write_probe.$$"
    if ! ( : >"$probe" ) 2>/dev/null; then
        log ERROR "PROM_FILE dir $prom_dir is not writable - refusing to run without metrics (Issue #4438)"
        exit 1
    fi
    rm -f "$probe" 2>/dev/null || true
    settle_pending_restart 0
    # 首启 last_restart_ts 缺失时补一个宽限基准（首次探活也能落在 grace 内）
    if [ ! -s "$RST_TS_FILE" ]; then
        write_num "$RST_TS_FILE" "$(date +%s)"
    fi
}

write_prom() { # 导出 textfile 指标（原子替换）；每轮 cycle 调用以刷新心跳/NRestarts
    local tmp="$PROM_FILE.tmp" r s n u role worker_valid=0 worker_nrestarts=""
    if ! {
        echo "# HELP restarts_total Worker restarts issued by grape-worker-watchdog (Issue #4438)"
        echo "# TYPE restarts_total counter"
        echo "restarts_total{unit=\"$UNIT\"} $(read_num "$RESTARTS_FILE")"
        echo "# HELP grape_worker_probe_success Whether the last watchdog probe succeeded (1/0)"
        echo "# TYPE grape_worker_probe_success gauge"
        echo "grape_worker_probe_success{host=\"$HOST_LABEL\",unit=\"$UNIT\"} $(read_num "$PROBE_OK_FILE")"
        echo "# HELP grape_worker_consecutive_failures Consecutive probe failures (reset on restart/success)"
        echo "# TYPE grape_worker_consecutive_failures gauge"
        echo "grape_worker_consecutive_failures{host=\"$HOST_LABEL\",unit=\"$UNIT\"} $(read_num "$CNT_FILE")"
        echo "# HELP grape_worker_watchdog_restarts_total Watchdog restarts by probe reason and restored outcome"
        echo "# TYPE grape_worker_watchdog_restarts_total counter"
        for r in probe_tcp_fail probe_timeout probe_http_error probe_other; do
            for s in 0 1; do
                n="$(wd_restart_count "$r" "$s")"
                echo "grape_worker_watchdog_restarts_total{unit=\"$UNIT\",reason=\"$r\",restored=\"$s\"} $n"
            done
        done
        echo "# HELP grape_watchdog_giveup_total Watchdog give-ups after backoff rounds exhausted (Issue #4438)"
        echo "# TYPE grape_watchdog_giveup_total counter"
        echo "grape_watchdog_giveup_total{unit=\"$UNIT\"} $(read_num "$GIVEUPS_FILE")"
        echo "# HELP grape_worker_unit_nrestarts_total systemd NRestarts for the worker unit (watchdog + self-healing restarts, Issue #4438)"
        echo "# TYPE grape_worker_unit_nrestarts_total counter"
        if read_unit_nrestarts "$UNIT"; then
            worker_valid=1
            worker_nrestarts="$NRESTARTS_VALUE"
            echo "grape_worker_unit_nrestarts_total{unit=\"$UNIT\"} $worker_nrestarts"
        fi
        echo "# HELP grape_watchdog_probe_timestamp_seconds Last watchdog probe-cycle timestamp (liveness heartbeat, Issue #4438)"
        echo "# TYPE grape_watchdog_probe_timestamp_seconds gauge"
        echo "grape_watchdog_probe_timestamp_seconds{unit=\"$UNIT\"} $(date +%s)"
        echo "# HELP grape_unit_nrestarts_total systemd NRestarts per grape role unit (four-role process-death probe, Issue #4567)"
        echo "# TYPE grape_unit_nrestarts_total counter"
        for u in $NRESTARTS_UNITS; do
            role="${u#grape@}"
            role="${role%.service}"
            if [ "$u" = "$UNIT" ]; then
                if [ "$worker_valid" = "1" ]; then
                    echo "grape_unit_nrestarts_total{unit=\"$u\",role=\"$role\"} $worker_nrestarts"
                fi
                continue
            fi
            if read_unit_nrestarts "$u"; then
                echo "grape_unit_nrestarts_total{unit=\"$u\",role=\"$role\"} $NRESTARTS_VALUE"
            fi
        done
    } >"$tmp" 2>/dev/null; then
        log ERROR "failed to write metrics textfile $tmp - metrics may be missing (Issue #4438)"
        return 1
    fi
    mv "$tmp" "$PROM_FILE" 2>/dev/null || {
        log ERROR "failed to replace metrics textfile $PROM_FILE - metrics may be missing (Issue #4438)"
        return 1
    }
}

tcp_open() {
    timeout "$3" bash -c "exec 3<>/dev/tcp/$1/$2" >/dev/null 2>&1
}

peer_probe() {
    local hp="$1" host port code
    host="${hp%%:*}"
    port="${hp##*:}"
    case "$port" in '' | *[!0-9]*)
        log WARN "PEERS 条目畸形：${hp}（期望 host:port 且端口为数字），已计为失败"
        return 1
        ;;
    esac
    tcp_open "$host" "$port" "$TCP_TIMEOUT" || return 1
    code="$(curl -s -m "$HTTP_TIMEOUT" -o /dev/null -w '%{http_code}' \
        "http://${host}:${port}${PING_PATH}" 2>/dev/null)"
    [ "$code" = "200" ]
}

probe() { # 设置 PROBE_STATUS：ok | tcp-fail | http-timeout | http-noreply | http-error:<code>
    PROBE_STATUS=""
    # 第一步 tcp 探活（与旧版一致）；启动期监听未就绪时恒 tcp-fail —— 由 grace 区分
    if ! tcp_open "$HOST" "$PORT" "$TCP_TIMEOUT"; then
        PROBE_STATUS="tcp-fail"
        return 1
    fi
    # 第二步 http 就绪探活
    local code rc
    code="$(curl -s -m "$HTTP_TIMEOUT" -o /dev/null -w '%{http_code}' \
        "http://${HOST}:${PORT}${PING_PATH}" 2>/dev/null)"
    rc=$?
    if [ "$rc" -eq 28 ]; then # curl: (28) Operation timed out —— SIGSTOP wedged 的典型形态
        PROBE_STATUS="http-timeout"
        return 1
    fi
    if [ "$code" = "200" ]; then
        PROBE_STATUS="ok"
        return 0
    fi
    if [ "$code" = "000" ] || [ -z "$code" ]; then
        PROBE_STATUS="http-noreply"
        return 1
    fi
    PROBE_STATUS="http-error:${code}"
    return 1
}

wait_ready() { # 重启后轮询 /api/ping 直到 200（最长 READY_TIMEOUT 秒）；READY_ELAPSED 返回耗时
    local elapsed=0 code
    READY_ELAPSED=0
    while [ "$elapsed" -lt "$READY_TIMEOUT" ]; do
        code="$(curl -s -m "$HTTP_TIMEOUT" -o /dev/null -w '%{http_code}' \
            "http://${HOST}:${PORT}${PING_PATH}" 2>/dev/null || true)"
        if [ "$code" = "200" ]; then
            READY_ELAPSED="$((elapsed + 1))"
            return 0
        fi
        sleep 2
        elapsed=$((elapsed + 2))
    done
    return 1
}

grace_ref() { # grace 基准：单元最近一次进入 active 的时间与 last_restart_ts 取较新者
    local unit_ts=""
    unit_ts="$(timeout "$SYSTEMCTL_TIMEOUT" systemctl show "$UNIT" -p ActiveEnterTimestamp --value 2>/dev/null | head -n1)"
    if [ -n "$unit_ts" ] && [ "$unit_ts" != "0" ]; then
        unit_ts="$(date -d "$unit_ts" +%s 2>/dev/null)" || unit_ts=""
    else
        unit_ts=""
    fi
    local local_ts
    local_ts="$(read_num "$RST_TS_FILE")"
    local ref=0
    case "$unit_ts" in '' | *[!0-9]*) ;; *) [ "$unit_ts" -gt "$ref" ] && ref="$unit_ts" ;; esac
    [ "$local_ts" -gt "$ref" ] && ref="$local_ts" || true
    echo "$ref"
}

shared_dependency_reason() {
    local status="$1" p
    if [ -n "$PEERS" ]; then
        local IFS=','
        for p in $PEERS; do
            [ -n "$p" ] || continue
            if ! peer_probe "$p"; then
                echo "peer ${p} 探活失败/事件循环冻结（含本机 ≥2 台）"
                return 0
            fi
        done
    fi
    if [ -n "$DB_PROBE_CMD" ]; then
        if ! timeout "$DB_PROBE_TIMEOUT" bash -c "$DB_PROBE_CMD" >/dev/null 2>&1; then
            echo "共享 DB 探活命令失败/超时（DB 延迟/锁等待可疑）"
            return 0
        fi
    fi
    if [ "$status" = "http-timeout" ]; then
        echo "探活形态 http-timeout（事件循环冻结，db_lock 拥塞事故签名）"
        return 0
    fi
    return 1
}

backoff_for() { # backoff_for <rounds_done>：第 rounds_done 轮失败后的退避秒数（序列封顶）
    local round="$1" i=0 d last=0
    for d in $BACKOFF; do
        i=$((i + 1))
        last="$d"
        if [ "$i" -ge "$round" ]; then
            echo "$d"
            return
        fi
    done
    echo "$last"
}

on_probe_ok() { # 探活成功：计数复位；若处于重启轮次/熔断状态则记恢复并复归
    local was_rounds
    was_rounds="$(read_num "$ROUNDS_FILE")"
    if [ "$was_rounds" -gt 0 ] || [ "$(read_num "$CNT_FILE")" -gt 0 ]; then
        write_num "$CNT_FILE" 0
        write_num "$ROUNDS_FILE" 0
        write_num "$GIVEUP_LOG_FILE" 0
        if [ "$was_rounds" -gt 0 ]; then
            log INFO "service recovered (probe ok) - watchdog protection resumed (was ${was_rounds} restart round(s))"
        fi
    fi
    return 0
}

restart_round() {
    local status="$1" fail="$2" shared_reason="${3:-}"
    local round restarted=0 jitter
    round="$(( $(read_num "$ROUNDS_FILE") + 1 ))"
    log ERROR "worker wedged for ${fail} probes (${status}) -> restarting ${UNIT} (round ${round}/${GIVEUP_ROUNDS})"
    if [ -n "$shared_reason" ] && [ "$JITTER" -gt 0 ]; then
        jitter=$(( (RANDOM % JITTER) + 1 ))
        log WARN "共享依赖可疑（判据: ${shared_reason}）- 随机错峰 ${jitter}s 后再重启 ${UNIT}"
        sleep "$jitter"
    fi
    write_num "$PENDING_RESTART_FILE" "$(normalize_reason "$status")"
    if systemctl restart "$UNIT" >/dev/null 2>&1; then
        restarted=1
    else
        log ERROR "systemctl restart ${UNIT} failed (check unit state / journalctl -u ${UNIT})"
    fi
    # 根因②修复：发出 restart 后立即把 fail_count 归零，下一轮从 0 重新累积
    write_num "$CNT_FILE" 0
    date +%s >"$RST_TS_FILE"
    bump "$RESTARTS_FILE"
    write_prom
    # 根因③修复：轮询就绪而非固定 sleep 5 后立即二启
    if [ "$restarted" = "1" ]; then
        if wait_ready; then
            log INFO "restart restored service (${PING_PATH} ok after ~${READY_ELAPSED}s)"
            settle_pending_restart 1
            write_num "$ROUNDS_FILE" 0
            return 0
        fi
    else
        log ERROR "systemctl restart ${UNIT} failed; marking restart as NOT restored"
    fi
    settle_pending_restart 0
    write_num "$ROUNDS_FILE" "$round"
    log ERROR "restart did NOT restore service (no ${PING_PATH} 200 within ${READY_TIMEOUT}s, last=${status}) - round ${round}/${GIVEUP_ROUNDS}"
    if [ "$round" -ge "$GIVEUP_ROUNDS" ]; then
        # 根因④修复：熔断 —— 停止重启，giveup 计数 + 告警；探活成功后自动复归
        bump "$GIVEUPS_FILE"
        write_prom
        log ERROR "watchdog GAVE UP after ${GIVEUP_ROUNDS} restart rounds: stop restarting ${UNIT} until it recovers (alert: GrapeWorkerWatchdogGiveup, metrics: grape_watchdog_giveup_total)"
        return 0
    fi
    local delay
    delay="$(backoff_for "$round")"
    log WARN "exponential backoff ${delay}s before next restart round (${round}/${GIVEUP_ROUNDS} done)"
    sleep "$delay"
}

cycle() {
    local status now ref age rounds fail_count last_notice shared_reason
    write_prom || true
    if probe; then
        PROBE_STATUS="ok"
        write_num "$PROBE_OK_FILE" 1
        on_probe_ok
        return 0
    fi
    status="$PROBE_STATUS"
    write_num "$PROBE_OK_FILE" 0
    now="$(date +%s)"
    ref="$(grace_ref)"
    rounds="$(read_num "$ROUNDS_FILE")"
    if [ "$ref" -gt 0 ] && [ $((now - ref)) -lt "$GRACE" ]; then
        # 根因①修复：宽限期内视为「启动中」，不计数、不重启
        age=$((now - ref))
        log WARN "probe failed (${status}) - worker starting (grace ${age}s/${GRACE}s), skip"
        return 0
    fi
    if [ "$rounds" -ge "$GIVEUP_ROUNDS" ]; then
        # 熔断开启：保持告警可见，不再重启；探活成功（on_probe_ok）后自动复归。
        # 日志 5min 节流（GRAPE_WATCHDOG_GIVEUP_LOG_INTERVAL），避免每 20s 刷 journal。
        last_notice="$(read_num "$GIVEUP_LOG_FILE")"
        if [ "$last_notice" -eq 0 ] || [ $((now - last_notice)) -ge "$GIVEUP_LOG_INTERVAL" ]; then
            log WARN "service still down (${status}) and watchdog gave up after ${rounds} restart round(s) - manual attention required (alert: GrapeWorkerWatchdogGiveup)"
            write_num "$GIVEUP_LOG_FILE" "$now"
        fi
        return 0
    fi
    fail_count="$(( $(read_num "$CNT_FILE") + 1 ))"
    write_num "$CNT_FILE" "$fail_count"
    log WARN "probe failed (${status}), consecutive=${fail_count}/${THRESHOLD}"
    shared_reason=""
    if [ "$fail_count" -ge "$SHARED_EVAL_AT" ]; then
        shared_reason="$(shared_dependency_reason "$status")"
        if [ -n "$shared_reason" ]; then
            log WARN "共享依赖可疑（判据: ${shared_reason}）- 先按共享依赖拥塞处理，升级重启前将随机错峰 ${JITTER}s 以内"
        fi
    fi
    if [ "$fail_count" -lt "$THRESHOLD" ]; then
        return 0
    fi
    restart_round "$status" "$fail_count" "$shared_reason"
}

main_loop() {
    ensure_state_dir
    if probe; then
        write_num "$PROBE_OK_FILE" 1
    else
        write_num "$PROBE_OK_FILE" 0
    fi
    write_prom || true
    log INFO "grape-worker-watchdog started (unit=${UNIT} probe=${HOST}:${PORT}${PING_PATH} interval=${PROBE_INTERVAL}s grace=${GRACE}s threshold=${THRESHOLD} ready_timeout=${READY_TIMEOUT}s giveup_rounds=${GIVEUP_ROUNDS} backoff=\"${BACKOFF}\" jitter=${JITTER}s peers=${PEERS:-none})"
    while :; do
        cycle
        sleep "$PROBE_INTERVAL"
    done
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main_loop
fi
