#!/usr/bin/env bash
# grape-worker-watchdog.sh — Grape worker 看门狗（Issue #4438 仓库受控版）
#
# 背景（Issue #4438，ecs-grape-master-004 生产事故）：旧版 /usr/local/bin 脚本在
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
#      → 连续重启轮次按指数退避（默认 5s→30s→120s→600s 封顶）；默认 4 轮仍不恢复
#        → 熔断：停止重启、grape_watchdog_giveup_total 递增并触发 critical 告警
#        （deploy/alerts.yml::GrapeWorkerWatchdogGiveup）。探活成功后状态自动复位、
#        恢复保护；看门狗自身 unit 为 Restart=on-failure（仅看门狗异常退出才拉起）。
#
# 指标（node_exporter textfile 采集；SRE 在部署阶段把本文件挂进 textfile 目录）：
#   $STATE_DIR/watchdog.prom
#     restarts_total{unit=…}                沿用生产既有指标名（累计 restart 次数）
#     grape_watchdog_giveup_total{unit=…}   熔断 giveup 累计次数
#
# 状态文件（$STATE_DIR，默认 /var/lib/grape/watchdog）：
#   fail_count        连续探活失败计数（restart 后立即归零）
#   rounds            未恢复的连续重启轮次（>= GIVEUP_ROUNDS 即熔断开启）
#   last_restart_ts   最近一次 restart 的 epoch 秒（grace 基准之一）
#   restarts_total / giveup_total   指标计数持久化
#
# 可调参数（环境变量覆盖，watchdog unit 经 /etc/grape/grape.env 注入）：
#   GRAPE_WATCHDOG_UNIT           探活/重启的 systemd 单元（默认 grape@worker.service）
#   GRAPE_WATCHDOG_HOST/PORT      探活地址（默认 127.0.0.1:38083，仓库事实源；
#                                 旧单机 8083 部署如 master-004 需覆写 PORT=8083）
#   GRAPE_WATCHDOG_PING_PATH      就绪探活路径（默认 /api/ping）
#   GRAPE_WATCHDOG_INTERVAL        探活周期秒（默认 20）
#   GRAPE_WATCHDOG_THRESHOLD       升级重启的连续失败阈值（默认 3）
#   GRAPE_WATCHDOG_GRACE           启动宽限秒（默认 90）
#   GRAPE_WATCHDOG_READY_TIMEOUT   重启后就绪轮询上限秒（默认 120）
#   GRAPE_WATCHDOG_GIVEUP_ROUNDS   熔断轮数（默认 4）
#   GRAPE_WATCHDOG_BACKOFF         退避序列（默认 "5 30 120 600"）
#   GRAPE_WATCHDOG_STATE_DIR       状态目录（默认 /var/lib/grape/watchdog）
#   GRAPE_WATCHDOG_LOG_FILE        追加日志文件（默认空 = 仅 journal）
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
PING_PATH="${GRAPE_WATCHDOG_PING_PATH:-/api/ping}"
PROBE_INTERVAL="$(num_or "${GRAPE_WATCHDOG_INTERVAL:-20}" 20)"
TCP_TIMEOUT="$(num_or "${GRAPE_WATCHDOG_TCP_TIMEOUT:-3}" 3)"
HTTP_TIMEOUT="$(num_or "${GRAPE_WATCHDOG_HTTP_TIMEOUT:-5}" 5)"
THRESHOLD="$(num_or "${GRAPE_WATCHDOG_THRESHOLD:-3}" 3)"
GRACE="$(num_or "${GRAPE_WATCHDOG_GRACE:-90}" 90)"
READY_TIMEOUT="$(num_or "${GRAPE_WATCHDOG_READY_TIMEOUT:-120}" 120)"
GIVEUP_ROUNDS="$(num_or "${GRAPE_WATCHDOG_GIVEUP_ROUNDS:-4}" 4)"
BACKOFF="${GRAPE_WATCHDOG_BACKOFF:-5 30 120 600}"
STATE_DIR="${GRAPE_WATCHDOG_STATE_DIR:-/var/lib/grape/watchdog}"
PROM_FILE="${GRAPE_WATCHDOG_PROM_FILE:-$STATE_DIR/watchdog.prom}"
LOG_FILE="${GRAPE_WATCHDOG_LOG_FILE:-}"

CNT_FILE="$STATE_DIR/fail_count"
ROUNDS_FILE="$STATE_DIR/rounds"
RST_TS_FILE="$STATE_DIR/last_restart_ts"
RESTARTS_FILE="$STATE_DIR/restarts_total"
GIVEUPS_FILE="$STATE_DIR/giveup_total"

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

write_num() { # write_num <file> <value>
    printf '%s\n' "$2" >"$1"
}

bump() { # bump <file>：计数 +1
    write_num "$1" "$(( $(read_num "$1") + 1 ))"
}

write_prom() { # 导出 textfile 指标（原子替换）
    {
        echo "# HELP restarts_total Worker restarts issued by grape-worker-watchdog (Issue #4438)"
        echo "# TYPE restarts_total counter"
        echo "restarts_total{unit=\"$UNIT\"} $(read_num "$RESTARTS_FILE")"
        echo "# HELP grape_watchdog_giveup_total Watchdog give-ups after backoff rounds exhausted (Issue #4438)"
        echo "# TYPE grape_watchdog_giveup_total counter"
        echo "grape_watchdog_giveup_total{unit=\"$UNIT\"} $(read_num "$GIVEUPS_FILE")"
    } >"$PROM_FILE.tmp" && mv "$PROM_FILE.tmp" "$PROM_FILE"
}

probe() { # 设置 PROBE_STATUS：ok | tcp-fail | http-timeout | http-noreply | http-error:<code>
    PROBE_STATUS=""
    # 第一步 tcp 探活（与旧版一致）；启动期监听未就绪时恒 tcp-fail —— 由 grace 区分
    if ! timeout "$TCP_TIMEOUT" bash -c "exec 3<>/dev/tcp/${HOST}/${PORT}" >/dev/null 2>&1; then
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
    unit_ts="$(systemctl show "$UNIT" -p ActiveEnterTimestamp --value 2>/dev/null | head -n1)"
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
        if [ "$was_rounds" -gt 0 ]; then
            log INFO "service recovered (probe ok) - watchdog protection resumed (was ${was_rounds} restart round(s))"
        fi
    fi
    return 0
}

restart_round() { # restart_round <probe_status> <fail_count>：单轮重启 + 就绪轮询 + 退避/熔断
    local status="$1" fail="$2"
    local round
    round="$(( $(read_num "$ROUNDS_FILE") + 1 ))"
    log ERROR "worker wedged for ${fail} probes (${status}) -> restarting ${UNIT} (round ${round}/${GIVEUP_ROUNDS})"
    if ! systemctl restart "$UNIT" >/dev/null 2>&1; then
        log ERROR "systemctl restart ${UNIT} failed (check unit state / journalctl -u ${UNIT})"
    fi
    # 根因②修复：发出 restart 后立即把 fail_count 归零，下一轮从 0 重新累积
    write_num "$CNT_FILE" 0
    date +%s >"$RST_TS_FILE"
    bump "$RESTARTS_FILE"
    write_prom
    # 根因③修复：轮询就绪而非固定 sleep 5 后立即二启
    if wait_ready; then
        log INFO "restart restored service (${PING_PATH} ok after ~${READY_ELAPSED}s)"
        write_num "$ROUNDS_FILE" 0
        return 0
    fi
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

cycle() { # 单个探活周期（测试直接驱动本函数）
    local status now ref age rounds fail_count
    if probe; then
        PROBE_STATUS="ok"
        on_probe_ok
        return 0
    fi
    status="$PROBE_STATUS"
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
        # 熔断开启：保持告警可见，不再重启；探活成功（on_probe_ok）后自动复归
        log ERROR "service still down (${status}) and watchdog gave up after ${rounds} restart round(s) - manual attention required (alert: GrapeWorkerWatchdogGiveup)"
        return 0
    fi
    fail_count="$(( $(read_num "$CNT_FILE") + 1 ))"
    write_num "$CNT_FILE" "$fail_count"
    log WARN "probe failed (${status}), consecutive=${fail_count}/${THRESHOLD}"
    if [ "$fail_count" -lt "$THRESHOLD" ]; then
        return 0
    fi
    restart_round "$status" "$fail_count"
}

main_loop() {
    mkdir -p "$STATE_DIR" 2>/dev/null || true
    write_prom
    log INFO "grape-worker-watchdog started (unit=${UNIT} probe=${HOST}:${PORT}${PING_PATH} interval=${PROBE_INTERVAL}s grace=${GRACE}s threshold=${THRESHOLD} ready_timeout=${READY_TIMEOUT}s giveup_rounds=${GIVEUP_ROUNDS} backoff=\"${BACKOFF}\")"
    while :; do
        cycle
        sleep "$PROBE_INTERVAL"
    done
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main_loop
fi
