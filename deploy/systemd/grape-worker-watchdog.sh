#!/usr/bin/env bash
set -uo pipefail

num_or() {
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
GIVEUP_LOG_INTERVAL="$(num_or "${GRAPE_WATCHDOG_GIVEUP_LOG_INTERVAL:-300}" 300)"
BACKOFF="${GRAPE_WATCHDOG_BACKOFF:-5 30 120 600}"
STATE_DIR="${GRAPE_WATCHDOG_STATE_DIR:-/var/lib/grape/watchdog}"
PROM_FILE="${GRAPE_WATCHDOG_PROM_FILE:-$STATE_DIR/watchdog.prom}"
LOG_FILE="${GRAPE_WATCHDOG_LOG_FILE:-}"

CNT_FILE="$STATE_DIR/fail_count"
ROUNDS_FILE="$STATE_DIR/rounds"
RST_TS_FILE="$STATE_DIR/last_restart_ts"
RESTARTS_FILE="$STATE_DIR/restarts_total"
GIVEUPS_FILE="$STATE_DIR/giveup_total"
GIVEUP_LOG_FILE="$STATE_DIR/giveup_last_log"

log() {
    local level="$1"; shift
    local line
    line="$(date '+%F %T') ${level}  $*"
    echo "$line"
    if [ -n "$LOG_FILE" ]; then
        echo "$line" >>"$LOG_FILE" 2>/dev/null || true
    fi
}

read_num() {
    local v
    v="$(cat -- "$1" 2>/dev/null)" || v=""
    case "$v" in '' | *[!0-9]*) echo 0 ;; *) echo "$v" ;; esac
}

read_unit_nrestarts() {
    local n
    n="$(systemctl show "$UNIT" -p NRestarts --value 2>/dev/null | head -n1)"
    case "$n" in '' | *[!0-9]*) echo 0 ;; *) echo "$n" ;; esac
}

write_num() {
    if ! printf '%s\n' "$2" >"$1" 2>/dev/null; then
        log ERROR "STATE_DIR not writable: failed to persist $1 - watchdog state would fail open, exiting"
        exit 1
    fi
}

bump() {
    write_num "$1" "$(( $(read_num "$1") + 1 ))"
}

ensure_state_dir() {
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
    if [ ! -s "$RST_TS_FILE" ]; then
        write_num "$RST_TS_FILE" "$(date +%s)"
    fi
}

write_prom() {
    local tmp="$PROM_FILE.tmp"
    if ! {
        echo "# HELP restarts_total Worker restarts issued by grape-worker-watchdog (Issue #4438)"
        echo "# TYPE restarts_total counter"
        echo "restarts_total{unit=\"$UNIT\"} $(read_num "$RESTARTS_FILE")"
        echo "# HELP grape_watchdog_giveup_total Watchdog give-ups after backoff rounds exhausted (Issue #4438)"
        echo "# TYPE grape_watchdog_giveup_total counter"
        echo "grape_watchdog_giveup_total{unit=\"$UNIT\"} $(read_num "$GIVEUPS_FILE")"
        echo "# HELP grape_worker_unit_nrestarts_total systemd NRestarts for the worker unit (watchdog + self-healing restarts, Issue #4438)"
        echo "# TYPE grape_worker_unit_nrestarts_total counter"
        echo "grape_worker_unit_nrestarts_total{unit=\"$UNIT\"} $(read_unit_nrestarts)"
        echo "# HELP grape_watchdog_probe_timestamp_seconds Last watchdog probe-cycle timestamp (liveness heartbeat, Issue #4438)"
        echo "# TYPE grape_watchdog_probe_timestamp_seconds gauge"
        echo "grape_watchdog_probe_timestamp_seconds{unit=\"$UNIT\"} $(date +%s)"
    } >"$tmp" 2>/dev/null; then
        log ERROR "failed to write metrics textfile $tmp - metrics may be missing (Issue #4438)"
        return 1
    fi
    mv "$tmp" "$PROM_FILE" 2>/dev/null || {
        log ERROR "failed to replace metrics textfile $PROM_FILE - metrics may be missing (Issue #4438)"
        return 1
    }
}

probe() {
    PROBE_STATUS=""
    if ! timeout "$TCP_TIMEOUT" bash -c "exec 3<>/dev/tcp/${HOST}/${PORT}" >/dev/null 2>&1; then
        PROBE_STATUS="tcp-fail"
        return 1
    fi
    local code rc
    code="$(curl -s -m "$HTTP_TIMEOUT" -o /dev/null -w '%{http_code}' \
        "http://${HOST}:${PORT}${PING_PATH}" 2>/dev/null)"
    rc=$?
    if [ "$rc" -eq 28 ]; then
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

wait_ready() {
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

grace_ref() {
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

backoff_for() {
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

on_probe_ok() {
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
    local status="$1" fail="$2"
    local round
    round="$(( $(read_num "$ROUNDS_FILE") + 1 ))"
    log ERROR "worker wedged for ${fail} probes (${status}) -> restarting ${UNIT} (round ${round}/${GIVEUP_ROUNDS})"
    if ! systemctl restart "$UNIT" >/dev/null 2>&1; then
        log ERROR "systemctl restart ${UNIT} failed (check unit state / journalctl -u ${UNIT})"
    fi
    write_num "$CNT_FILE" 0
    date +%s >"$RST_TS_FILE"
    bump "$RESTARTS_FILE"
    write_prom
    if wait_ready; then
        log INFO "restart restored service (${PING_PATH} ok after ~${READY_ELAPSED}s)"
        write_num "$ROUNDS_FILE" 0
        return 0
    fi
    write_num "$ROUNDS_FILE" "$round"
    log ERROR "restart did NOT restore service (no ${PING_PATH} 200 within ${READY_TIMEOUT}s, last=${status}) - round ${round}/${GIVEUP_ROUNDS}"
    if [ "$round" -ge "$GIVEUP_ROUNDS" ]; then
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
    local status now ref age rounds fail_count last_notice
    write_prom || true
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
        age=$((now - ref))
        log WARN "probe failed (${status}) - worker starting (grace ${age}s/${GRACE}s), skip"
        return 0
    fi
    if [ "$rounds" -ge "$GIVEUP_ROUNDS" ]; then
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
    if [ "$fail_count" -lt "$THRESHOLD" ]; then
        return 0
    fi
    restart_round "$status" "$fail_count"
}

main_loop() {
    ensure_state_dir
    write_prom || true
    log INFO "grape-worker-watchdog started (unit=${UNIT} probe=${HOST}:${PORT}${PING_PATH} interval=${PROBE_INTERVAL}s grace=${GRACE}s threshold=${THRESHOLD} ready_timeout=${READY_TIMEOUT}s giveup_rounds=${GIVEUP_ROUNDS} backoff=\"${BACKOFF}\")"
    while :; do
        cycle
        sleep "$PROBE_INTERVAL"
    done
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main_loop
fi
