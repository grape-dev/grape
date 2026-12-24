#!/usr/bin/env bash
set -euo pipefail

ROLES="mgmt event worker insight"
UNIT_DIR=/etc/systemd/system
ENV_DIR=/etc/grape
ENV_FILE="$ENV_DIR/grape-3db.env"
DEFAULT_STAGE_ENV=/home/grape/.grape-rds-stage.env
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NODE_IP=""
DRY_RUN=0
SRC_ENV=""

while [ $# -gt 0 ]; do
    case "$1" in
        --3db-env) SRC_ENV="${2:-}"; shift 2 ;;
        --repo)    REPO="${2:-}"; shift 2 ;;
        --node-ip) NODE_IP="${2:-}"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        -h|--help) sed -n '2,26p' "${BASH_SOURCE[0]}"; exit 0 ;;
        *) echo "unknown arg: $1" >&2; exit 2 ;;
    esac
done

say() { echo "[supervise] $*"; }
run() {
    if [ "$DRY_RUN" = "1" ]; then echo "[dry-run] $*"; else eval "$@"; fi
}

env_get() {
    [ -r "$1" ] || return 0
    sed -n "s/^[[:space:]]*\(export[[:space:]]\+\)\?$2=//p" "$1" | tail -n1 \
        | sed -e 's/^["'\'']//' -e 's/["'\'']$//' -e 's/[[:space:]]*#.*$//'
}

worker_port_fact_source() {
    local f="$REPO/scripts/grape-systemd-run.sh" p=""
    if [ -r "$f" ]; then
        p="$(awk '
            /^[[:space:]]*worker\)/ {
                for (i = 1; i <= NF; i++) {
                    if ($i ~ /^port=/) { gsub(/[^0-9]/, "", $i); print $i; exit }
                }
            }' "$f" 2>/dev/null)"
    fi
    [ -n "$p" ] && echo "$p"
}

install_worker_watchdog() {
    local env_file="$ENV_DIR/grape.env"
    local expected_port watchdog_port state_dir
    expected_port="$(env_get "$env_file" GRAPE_WORKER_PORT)"
    [ -n "$expected_port" ] || expected_port="$(worker_port_fact_source)"
    [ -n "$expected_port" ] || expected_port="${PORT[worker]}"
    watchdog_port="$(env_get "$env_file" GRAPE_WATCHDOG_PORT)"
    [ -n "$watchdog_port" ] || watchdog_port=38083
    if [ "$watchdog_port" != "$expected_port" ]; then
        echo "ERROR: GRAPE_WATCHDOG_PORT=$watchdog_port 与 worker 端口事实源 $expected_port 不一致" >&2
        echo "       修复：在 $env_file 设置 GRAPE_WATCHDOG_PORT=$expected_port（或修正 GRAPE_WORKER_PORT）后重跑；" >&2
        echo "       否则探活恒失败 → 3 次阈值 → 4 轮熔断 giveup critical（Issue #4438 事故形态）。" >&2
        exit 1
    fi
    say "watchdog 端口一致性核对通过：watchdog=$watchdog_port worker=$expected_port"

    if [ ! -f "$REPO/deploy/systemd/grape-worker-watchdog.sh" ]; then
        echo "WARN: 缺少 $REPO/deploy/systemd/grape-worker-watchdog.sh，跳过看门狗安装" >&2
        return 0
    fi
    run "install -m 755 '$REPO/deploy/systemd/grape-worker-watchdog.sh' '/usr/local/bin/grape-worker-watchdog.sh'"
    if [ ! -f "$REPO/deploy/systemd/grape-worker-watchdog.service" ]; then
        echo "WARN: 缺少 $REPO/deploy/systemd/grape-worker-watchdog.service，只更新脚本不动 unit" >&2
        return 0
    fi
    run "install -m 644 '$REPO/deploy/systemd/grape-worker-watchdog.service' '$UNIT_DIR/grape-worker-watchdog.service'"
    run "systemctl daemon-reload"
    run "systemctl enable grape-worker-watchdog.service"

    state_dir="$(env_get "$env_file" GRAPE_WATCHDOG_STATE_DIR)"
    [ -n "$state_dir" ] || state_dir=/var/lib/grape/watchdog
    if [ "$DRY_RUN" = "1" ]; then
        echo "[dry-run] install -d -m 755 $state_dir && date +%s > $state_dir/last_restart_ts（仅文件缺失时）"
    else
        install -d -m 755 "$state_dir" 2>/dev/null || true
        if [ ! -s "$state_dir/last_restart_ts" ]; then
            date +%s >"$state_dir/last_restart_ts" 2>/dev/null || true
        fi
    fi

    run "systemctl restart grape-worker-watchdog.service"
    say "watchdog → /usr/local/bin/grape-worker-watchdog.sh + grape-worker-watchdog.service (Issue #4438)"
}

if [ "$(id -u)" != "0" ] && [ "$DRY_RUN" != "1" ]; then
    echo "需要 root：sudo $0 $*（只做体检不看改动可加 --dry-run）" >&2
    exit 1
fi
[ -x "$REPO/venv/bin/python" ] || { echo "找不到 venv：$REPO/venv/bin/python" >&2; exit 1; }
[ -f "$UNIT_DIR/grape@.service" ] || { echo "缺少 $UNIT_DIR/grape@.service（先安装 unit 模板）" >&2; exit 1; }

if [ -z "$SRC_ENV" ] && [ -r "$DEFAULT_STAGE_ENV" ]; then
    SRC_ENV="$DEFAULT_STAGE_ENV"
fi
USE_3DB=0
if [ -n "$SRC_ENV" ]; then
    [ -r "$SRC_ENV" ] || { echo "三库 DSN 文件不可读：$SRC_ENV" >&2; exit 1; }
    for _v in GRAPE_DSN_MGMT GRAPE_DSN_RUNTIME GRAPE_DSN_INSIGHT; do
        grep -q "^${_v}=mysql://" "$SRC_ENV" || {
            echo "$SRC_ENV 缺少 $_v=mysql://...（三库模式需要三条 DSN）" >&2; exit 1; }
    done
    USE_3DB=1
else
    say "未提供三库 DSN 文件 → 按单库/领域库模式托管（等价于 grape-systemd-run.sh 原行为）"
fi

if [ -z "$NODE_IP" ]; then
    NODE_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
fi
[ -n "$NODE_IP" ] || { echo "拿不到本机私网 IP，请用 --node-ip 指定（GSB 注册地址必须跨节点可达）" >&2; exit 1; }

say "repo=$REPO node_ip=$NODE_IP 3db=$USE_3DB 源DSN=${SRC_ENV:-<none>}"

if [ "$USE_3DB" = "1" ]; then
    if [ "$(readlink -f "$SRC_ENV")" != "$(readlink -f "$ENV_FILE" 2>/dev/null || echo "$ENV_FILE")" ]; then
        run "install -d -m 755 $ENV_DIR"
        run "install -m 640 -g grape '$SRC_ENV' '$ENV_FILE'"
        say "DSN 文件 → $ENV_FILE (root:grape 640)"
    else
        say "DSN 文件已在 $ENV_FILE（原地使用）"
    fi
    if [ "$DRY_RUN" = "0" ]; then
        runuser -u grape -- test -r "$ENV_FILE" || { echo "grape 用户读不到 $ENV_FILE" >&2; exit 1; }
    fi
fi

declare -A PORT=( [mgmt]=38081 [event]=38082 [worker]=38083 [insight]=38084 )
for role in $ROLES; do
    dropin_dir="$UNIT_DIR/grape@$role.service.d"
    dropin="$dropin_dir/20-3db.conf"
    run "install -d -m 755 $dropin_dir"
    body="[Service]\n# 由 scripts/install-grape-systemd.sh 生成：systemd 等价于 deploy/deploy3db.sh\nEnvironment=GRAPE_GSB_BASE_URL=http://${NODE_IP}:${PORT[$role]}\n"
    if [ "$USE_3DB" = "1" ]; then
        body="${body}Environment=GRAPE_3DB_ENV=${ENV_FILE}\n"
    fi
    if [ "$DRY_RUN" = "1" ]; then
        echo "[dry-run] 写 $dropin:"; printf "%b" "$body" | sed 's/^/    /'
    else
        printf "%b" "$body" > "$dropin"
        say "drop-in → $dropin"
    fi
    if [ "$role" = "worker" ]; then
        if [ -f "$REPO/deploy/systemd/grape-worker-oom.conf" ]; then
            run "install -m 644 '$REPO/deploy/systemd/grape-worker-oom.conf' '$dropin_dir/30-worker-oom.conf'"
            say "drop-in → $dropin_dir/30-worker-oom.conf (MemoryHigh/MemoryMax + RestartSec=1)"
        else
            echo "WARN: 缺少 $REPO/deploy/systemd/grape-worker-oom.conf，worker 内存上限不会生效" >&2
        fi
    fi
done

stop_nohup() {
    local stopped=0 role f pid port unit_pid
    for role in $ROLES; do
        f="/home/grape/3db-$role.pid"
        [ -f "$f" ] || continue
        pid="$(cat "$f" 2>/dev/null || true)"
        unit_pid="$(systemctl show -p MainPID --value "grape@$role.service" 2>/dev/null || echo 0)"
        if [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null && [ "$pid" != "${unit_pid:-0}" ]; then
            say "停止 nohup 进程 $role pid=$pid"
            kill "$pid" 2>/dev/null || true
            stopped=1
        fi
        rm -f "$f"
    done
    [ "$stopped" = "1" ] && sleep 3
    for role in $ROLES; do
        port="${PORT[$role]}"
        pid="$(ss -tlnp 2>/dev/null | awk -v p=":$port" '$4 ~ p {print $NF}' \
            | grep -oP 'pid=\K[0-9]+' | head -1 || true)"
        [ -z "${pid:-}" ] && continue
        unit_pid="$(systemctl show -p MainPID --value "grape@$role.service" 2>/dev/null || echo 0)"
        if [ "$pid" != "${unit_pid:-0}" ]; then
            say "释放端口 $port（残留 pid=$pid 非 systemd MainPID）"
            kill "$pid" 2>/dev/null || true
        fi
    done
    sleep 1
}
[ "$DRY_RUN" = "1" ] && echo "[dry-run] stop_nohup()" || stop_nohup

run "systemctl daemon-reload"
units=""
for role in $ROLES; do units="$units grape@$role"; done
run "systemctl enable --now $units" || { echo "enable/start 失败，查 journalctl -u grape@mgmt -n 50" >&2; exit 1; }
if [ "$DRY_RUN" = "1" ]; then
    say "dry-run 结束：以上为将要执行的改动，未做 enable / 健康核对"
    install_worker_watchdog
    exit 0
fi

health_path() { case "$1" in mgmt|insight) echo /api/health ;; *) echo /health ;; esac; }

ok=0
for _ in $(seq 1 30); do
    up=0
    for role in $ROLES; do
        curl -s -m 2 "http://127.0.0.1:${PORT[$role]}$(health_path "$role")" >/dev/null 2>&1 && up=$((up+1))
    done
    [ "$up" -eq 4 ] && { ok=1; break; }
    sleep 2
done

printf '\n%-8s %-7s %-9s %-9s %-8s %s\n' ROLE PORT UNIT_PID HEALTH_PID STATE HTTP
mismatch=0
for role in $ROLES; do
    port="${PORT[$role]}"
    unit_pid="$(systemctl show -p MainPID --value "grape@$role.service" 2>/dev/null || echo 0)"
    health_pid="$(curl -s -m 3 "http://127.0.0.1:$port/health" 2>/dev/null \
        | python3 -c 'import json,sys;print(json.load(sys.stdin).get("pid","-"))' 2>/dev/null || echo -)"
    [ "$unit_pid" != "$health_pid" ] && mismatch=1
    state="$(systemctl is-active "grape@$role.service" 2>/dev/null || true)"
    code="$(curl -s -m 3 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port$(health_path "$role")" 2>/dev/null || echo 000)"
    printf '%-8s %-7s %-9s %-9s %-8s %s\n' "$role" "$port" "$unit_pid" "$health_pid" "$state" "$code"
done
[ "$mismatch" = "1" ] && say "WARN: 有角色 MainPID != /health pid（可能仍在跑旧进程或端口被占）" >&2

echo
if [ "$ok" = "1" ]; then
    say "四进程已由 systemd 托管并通过健康检查（Restart=always 生效，MainPID 应为 systemctl 所有）"
else
    say "WARN: 未达到 4/4 健康，查 journalctl -u grape@mgmt -n 80 / /home/grape/grape-logs/*.log" >&2
fi

if [ "$ok" = "1" ]; then
    install_worker_watchdog
else
    echo "WARN: 四进程未全部健康，跳过 worker 看门狗安装/启动（避免对启动中/异常 worker 立即 restart）" >&2
fi

cat <<'NEXT'

后续：
  重启全部角色   systemctl restart grape@mgmt grape@event grape@worker grape@insight
  单角色重启     systemctl restart grape@worker
  查状态         systemctl status grape@mgmt --no-pager -n 0
  查内存限额     systemctl show grape@worker -p MemoryAccounting,MemoryHigh,MemoryMax
  验证自愈       kill -9 $(systemctl show -p MainPID --value grape@worker)；约 1s 后自动拉起
  回滚到 nohup   systemctl disable --now grape@{mgmt,event,worker,insight} && bash deploy/deploy3db.sh

注意：启用托管后 deploy/deploy3db.sh 会拒绝执行（会与 Restart=always 抢端口）。
NEXT