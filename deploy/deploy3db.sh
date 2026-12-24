#!/usr/bin/env bash
_DEPLOY_T0=$(date +%s)
set -u

_units_on=0
_units_enabled=""
for _r in mgmt event worker insight; do
  if systemctl is-active -q "grape@$_r.service" 2>/dev/null; then
    _units_on=1
  elif [ -L "/etc/systemd/system/multi-user.target.wants/grape@$_r.service" ]; then
    _units_enabled="$_units_enabled $_r"
  fi
done
if [ -n "$_units_enabled" ]; then
  echo "[3db] 提示: 这些角色已 enable 但当前未运行:$_units_enabled" >&2
  echo "[3db]       若要用 systemd 托管: systemctl start grape@{mgmt,event,worker,insight}" >&2
fi
_SYSTEMD_MODE=0
if [ "$_units_on" = "1" ]; then
  _SYSTEMD_MODE=1
  echo "[3db] systemd 模式：将通过 systemctl restart grape@{mgmt,event,worker,insight} 部署"
  echo "[3db] （回到 nohup 方式: systemctl disable --now grape@{mgmt,event,worker,insight}）"
fi
_self_candidate="$(readlink -f "$(dirname "$0")/.." 2>/dev/null || true)"
_SELF="$_self_candidate"
_is_checkout() { [ -d "$1/src/api/frontend/app" ]; }
if ! _is_checkout "$_SELF"; then
  _pwd_real="$(readlink -f "${PWD:-/}" 2>/dev/null || echo /)"
  _fallback=""
  for _c in /home/*/grape-new-version2; do
    _c="$(readlink -f "$_c" 2>/dev/null)" || continue
    _is_checkout "$_c" || continue
    case "$_pwd_real/" in
      "$_c/"*) _fallback="$_c"; break ;;
    esac
    [ -z "$_fallback" ] && _fallback="$_c"
  done
  if [ -n "$_fallback" ]; then
    _SELF="$_fallback"
    echo "[3db] WARN: 脚本不在 checkout 内（$_self_candidate），改用 $_SELF" >&2
  fi
fi
if ! _is_checkout "$_SELF"; then
  echo "[3db] FAIL: 找不到可用 checkout（需含 src/api/frontend/app），请从 checkout 内运行" >&2
  exit 1
fi
REPO="$_SELF"
LOGS=/home/grape/grape-logs
mkdir -p "$LOGS"
cd "$REPO" || exit 1

set -a
[ -f .env ] && . ./.env
. /home/grape/.grape-rds-stage.env
set +a
export GRAPE_DOMAIN_LIB=1
export PYTHONUNBUFFERED=1
export PATH="$REPO/venv/bin:$PATH"

PY="$REPO/venv/bin/python"

export HOME="${HOME:-/root}"
export PATH="$HOME/.local/bin:$HOME/.local/npm-global/bin:$HOME/.local/share/pnpm:/usr/local/bin:$PATH"

_MODS="grape_server grape_event_server grape_worker_server grape_insight_server"

stop_ports() {
  for role in mgmt event worker insight; do
    f="/home/grape/$role.pid"
    [ -f "$f" ] && { kill "$(cat "$f")" 2>/dev/null; rm -f "$f"; }
  done
  for port in 38081 38082 38083 38084; do
    pid=$(ss -tlnp 2>/dev/null | awk -v p=":$port" '$4 ~ p {print $NF}' | grep -oP 'pid=\K[0-9]+' | head -1)
    [ -n "${pid:-}" ] && kill "$pid" 2>/dev/null
  done
  sleep 2
  for mod in $_MODS; do
    for pid in $(pgrep -f "uvicorn src.api.$mod:app" 2>/dev/null); do kill "$pid" 2>/dev/null; done
  done
  sleep 2
  for mod in $_MODS; do
    for pid in $(pgrep -f "uvicorn src.api.$mod:app" 2>/dev/null); do kill -9 "$pid" 2>/dev/null; done
  done
  sleep 1
  for port in 38081 38082 38083 38084; do
    ss -tln 2>/dev/null | grep -q ":$port " && echo "[3db] WARN: port $port still bound after stop"
  done
}

start_one() {
  role=$1; module=$2; port=$3; mport=$4; dsn=$5
  case "$role" in
    mgmt)    _mig_owner="mgmt" ;;
    event)   _mig_owner="runtime" ;;
    insight) _mig_owner="insight" ;;
    *)       _mig_owner="" ;;
  esac
  if [ "$role" = "mgmt" ]; then
    export GRAPE_AUTHZ_DSN="${GRAPE_AUTHZ_DSN:-$dsn}"
  else
    unset GRAPE_AUTHZ_DSN
  fi
  _c=${dsn#mysql://}; _u=${_c%%:*}; _r=${_c#*:}; _p=${_r%%@*}; _hp=${_r#*@}
  _h=${_hp%%:*}; _pp=${_hp#*:}; _pp=${_pp%%/*}; _d=${_hp#*/}
  DEVOPS_DB_HOST="$_h" DEVOPS_DB_PORT="$_pp" DEVOPS_DB_USER="$_u" \
  DEVOPS_DB_PASSWORD="$_p" DEVOPS_DB_NAME="$_d" \
  METRICS_ADDR="127.0.0.1:$mport" GRAPE_SERVICE_NAME="$role" \
  GRAPE_MIGRATION_OWNER="$_mig_owner" GRAPE_DOMAIN_LIB="1" \
  GRAPE_OTLP_ENDPOINT="http://127.0.0.1:4317" GRAPE_TRACE_SERVICE="grape-$role" \
  GRAPE_TRACE_RATIO="0.5" \
  nohup "$PY" -m uvicorn "$module:app" --host 0.0.0.0 --port "$port" --workers 1 \
    >> "$LOGS/$role.log" 2>&1 &
  echo $! > "/home/grape/$role.pid"
}

if ! "$PY" scripts/verify_nginx_upstream.py; then
  echo "[3db] FAIL: 网关 /api/runtime* 上游归属校验未通过（见上），已中止部署。" >&2
  echo "[3db]       可用 GRAPE_NGINX_CONF 指定待检的网关配置；过渡端口用 GRAPE_PROCESS_PORTS。" >&2
  exit 1
fi

if [ "$_SYSTEMD_MODE" = "1" ]; then
  _rst_fail=0
  for _r in mgmt event worker insight; do
    ( systemctl restart "grape@$_r" || exit 9 ) &
  done
  for _u in $(systemctl list-units --type=service --state=active --no-legend --no-pager \
                'grape-*.service' 2>/dev/null | awk '{print $1}'); do
    case "$_u" in
      grape-*.service) ( systemctl restart "$_u" || exit 9 ) & ;;
    esac
  done
  for _job in $(jobs -p); do
    wait "$_job" || _rst_fail=1
  done
  [ "$_rst_fail" -eq 0 ] || { echo "[3db] FAIL: systemctl restart 失败" >&2; exit 1; }
else
  stop_ports
  GRAPE_GSB_SELFTEST_INTERVAL=60 \
  start_one mgmt    src.api.grape_server         38081 39081 "$GRAPE_DSN_MGMT"
  start_one event   src.api.grape_event_server   38082 39082 "$GRAPE_DSN_RUNTIME"
  start_one worker  src.api.grape_worker_server  38083 39083 "$GRAPE_DSN_RUNTIME"
  start_one insight src.api.grape_insight_server 38084 39084 "$GRAPE_DSN_INSIGHT"
fi

echo "[3db] DOMAIN_LIB=$GRAPE_DOMAIN_LIB  mgmt=$GRAPE_DSN_MGMT" | sed 's#//[^@]*@#//***@#g'
_healthy_pids() {
  local up=0 p _d
  _d=$(mktemp -d 2>/dev/null || echo /tmp/3dbprobe.$$)
  mkdir -p "$_d"
  for p in 38081 38082 38083 38084; do
    (
      path=/api/health; case $p in 38082|38083) path=/health ;; esac
      curl -s -m 1 -o /dev/null "http://127.0.0.1:$p$path" 2>/dev/null && : > "$_d/$p"
    ) &
  done
  wait
  up=$(ls "$_d" 2>/dev/null | wc -l)
  rm -rf "$_d" 2>/dev/null || true
  echo "$up"
}
_wait_healthy() {
  local i up
  for i in $(seq 1 40); do
    up=$(_healthy_pids)
    [ "$up" -eq 4 ] && return 0
    sleep 0.5
  done
  local mgmt_up=0 p
  for p in 38082 38083 38084; do
    path=/health
    curl -s -m 1 -o /dev/null "http://127.0.0.1:$p$path" 2>/dev/null && mgmt_up=$((mgmt_up+1))
  done
  if [ "$mgmt_up" -eq 3 ]; then
    echo "[3db] 三个快角色已就绪，mgmt 仍在启动（迁移/sync/probe，已知约 60s）"
    for i in $(seq 1 80); do
      curl -s -m 1 -o /dev/null "http://127.0.0.1:38081/api/health" 2>/dev/null && return 0
      sleep 0.5
    done
  fi
  return 1
}
if _wait_healthy; then
  echo "[3db] all 4 processes healthy"
else
  _stuck=""
  _sd=$(mktemp -d 2>/dev/null || echo /tmp/3dbstuck.$$)
  mkdir -p "$_sd"
  for pair in "38081:mgmt" "38082:event" "38083:worker" "38084:insight"; do
    (
      _p=${pair%%:*}; _role=${pair##*:}
      path=/api/health; case $_p in 38082|38083) path=/health ;; esac
      code=$(curl -s -m 1 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$_p$path" 2>/dev/null)
      [ "$code" != "200" ] && : > "$_sd/$_role"
    ) &
  done
  wait
  _stuck=$(ls "$_sd" 2>/dev/null | tr '\n' ' ')
  rm -rf "$_sd" 2>/dev/null || true
  if [ -n "$_stuck" ]; then
    echo "[3db] WARN: 这些角色未就绪:$_stuck —— 判定为启动瞬态，单独重启一次再等一轮"
    for _role in $_stuck; do
      if [ "$_SYSTEMD_MODE" = "1" ]; then
        systemctl restart "grape@$_role" 2>/dev/null || true
      fi
    done
    if _wait_healthy; then
      echo "[3db] all 4 processes healthy (after one restart)"
    else
      echo "[3db] FAIL: 重启一次后仍未全部就绪（见下方 status）" >&2
      _unhealthy=1
    fi
  fi
fi

if [ -f scripts/authz_reconcile.py ]; then
  echo "[3db] authz reconcile (only-add) ..."
  if GRAPE_AUTHZ_DSN="$GRAPE_DSN_MGMT" "$PY" scripts/authz_reconcile.py --only-add --apply; then
    echo "[3db] authz reconcile done"
    if [ "$_SYSTEMD_MODE" = "1" ]; then
      systemctl restart grape@mgmt 2>/dev/null || true
      _wait_healthy || true
    else
      GRAPE_AUTHZ_DSN="$GRAPE_DSN_MGMT" "$PY" scripts/authz_backfill_api_keys.py --apply || true
    fi
  else
    echo "[3db] WARN: authz reconcile failed（不阻断部署，需人工检查）" >&2
  fi
fi

_APP="$_SELF/src/api/frontend/app"
_DIST="$_SELF/src/api/frontend/static-dist/viewjs"
_VUE_SENTINEL="$_SELF/src/api/frontend/static-dist/index.html"
_SHELL_SRC="$_SELF/src/api/frontend/shell/js"
_SHELL_DIST="$_SELF/src/api/frontend/shell-dist/js"
_SHELL_SENTINEL="$_SHELL_DIST/api.js"
if [ ! -f "$_SHELL_SENTINEL" ] || [ ! -f "$_VUE_SENTINEL" ]; then
  _fe_missing=1
else
  _fe_missing=0
fi
_self_owner=$(stat -c %U "$_SELF" 2>/dev/null || echo root)
for _nbin in "/home/$_self_owner/.local/node/bin" "/home/$_self_owner/.nvm/versions/node/"*/bin; do
  [ -x "$_nbin/npm" ] && PATH="$_nbin:$PATH"
done
export PATH
if [ -d "$_APP/node_modules" ] && command -v npm >/dev/null 2>&1; then
  _stale=$_fe_missing
  if [ "$_stale" = "0" ]; then
    [ -n "$(find "$_APP/src" -type f -newer "$_VUE_SENTINEL" -print -quit 2>/dev/null)" ] && _stale=1
    [ -n "$(find "$_SHELL_SRC" -type f -newer "$_SHELL_SENTINEL" -print -quit 2>/dev/null)" ] && _stale=1
  fi
  if [ "$_stale" = "1" ]; then
    echo "[3db] frontend: 源码比产物新，开始构建"
    if ( cd "$_APP" && npm run build >/tmp/grape-fe-build.log 2>&1 ); then
      echo "[3db] frontend: 构建完成（$(ls "$_DIST" 2>/dev/null | wc -l) 个 view，$(ls "$_SHELL_DIST" 2>/dev/null | wc -l) 个 shell js）"
      if command -v python3 >/dev/null 2>&1; then
        if ! python3 "$_SELF/scripts/check_frontend_syntax_target.py" --require-artifacts; then
          echo "[3db] FAIL: 前端产物含 ES2020+ 语法（见上），部署中止；修 build.target 后重新构建" >&2
          exit 1
        fi
      else
        echo "[3db] WARN: 无 python3，跳过前端产物语法门禁" >&2
      fi
    else
      if [ ! -f "$_SHELL_SENTINEL" ]; then
        echo "[3db] FAIL: 前端构建失败且无转译产物（$_SHELL_SENTINEL），部署中止；日志 /tmp/grape-fe-build.log" >&2
        exit 1
      fi
      echo "[3db] WARN: 前端构建失败，沿用既有产物（日志 /tmp/grape-fe-build.log）" >&2
    fi
  else
    echo "[3db] frontend: 产物已最新，跳过构建"
  fi
else
  if [ ! -f "$_SHELL_SENTINEL" ]; then
    echo "[3db] FAIL: 无 node_modules 或 npm，且缺少 legacy shell 转译产物（$_SHELL_SENTINEL），部署中止" >&2
    echo "        请先在有 npm 的环境构建：cd src/api/frontend/app && npm ci && npm run build" >&2
    exit 1
  fi
  echo "[3db] WARN: 无 node_modules 或 npm，沿用既有产物（无法重新构建）"
fi

_mirror_dir() {
  _src=$1; _dst=$2; _dst_owner=$3
  [ -d "$_src" ] || return 0
  mkdir -p "$_dst" || return 1
  rm -rf "$_dst.bak" 2>/dev/null
  cp -a "$_dst/." "$_dst.bak/" 2>/dev/null || true
  _rc=0
  if command -v rsync >/dev/null 2>&1; then
    rsync -a --checksum "$_src/" "$_dst/" || _rc=$?
  else
    cp -a "$_src/." "$_dst/" || _rc=$?
  fi
  if [ -n "$_dst_owner" ]; then
    chown -R "$_dst_owner:$_dst_owner" "$_dst" 2>/dev/null || true
  fi
  return "$_rc"
}
for _co in /home/*/grape-new-version2; do
  [ -d "$_co/.grape/skills" ] || continue
  [ "$(readlink -f "$_co")" = "$_SELF" ] && continue
  _own=$(stat -c %U "$_co" 2>/dev/null || echo root)
  if _mirror_dir "$_SELF/.grape/skills" "$_co/.grape/skills" "$_own"; then
    echo "[3db] skills mirrored -> $_co（$(find "$_co/.grape/skills" -type f 2>/dev/null | wc -l) 文件，备份 $_co/.grape/skills.bak）"
  else
    echo "[3db] WARN: skills 镜像失败 -> $_co（备份仍保留在 $_co/.grape/skills.bak）" >&2
  fi
  if [ -d "$_co/src/api/frontend/static-dist" ] && [ -d "$_SELF/src/api/frontend/static-dist" ]; then
    if _mirror_dir "$_SELF/src/api/frontend/static-dist" "$_co/src/api/frontend/static-dist" "$_own"; then
      mkdir -p "$_co/src/api/frontend/shell"
      cp -f "$_SELF/src/api/frontend/shell/index.html" "$_co/src/api/frontend/shell/index.html" 2>/dev/null || true
      chown -R "$_own:$_own" "$_co/src/api/frontend/shell" 2>/dev/null || true
      echo "[3db] frontend dist mirrored -> $_co（$(ls "$_co/src/api/frontend/static-dist/viewjs" 2>/dev/null | wc -l) 个 view，备份 $_co/src/api/frontend/static-dist.bak）"
    else
      echo "[3db] WARN: frontend dist 镜像失败 -> $_co（备份仍保留在 $_co/src/api/frontend/static-dist.bak）" >&2
    fi
  fi
  if [ -d "$_SELF/src/api/frontend/shell-dist" ]; then
    if _mirror_dir "$_SELF/src/api/frontend/shell-dist" "$_co/src/api/frontend/shell-dist" "$_own"; then
      echo "[3db] shell-dist mirrored -> $_co（$(ls "$_co/src/api/frontend/shell-dist/js" 2>/dev/null | wc -l) 个 js，备份 $_co/src/api/frontend/shell-dist.bak）"
    else
      echo "[3db] WARN: shell-dist 镜像失败 -> $_co（备份仍保留在 $_co/src/api/frontend/shell-dist.bak）" >&2
    fi
  fi
done

echo "[3db] status:"
for p in 38081 38082 38083 38084; do
  path=/api/health; case $p in 38082|38083) path=/health ;; esac
  code=$(curl -s -m 3 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$p$path")
  echo "  127.0.0.1:$p$path -> $code"
done
for mod in $_MODS; do
  n=$(pgrep -cf "uvicorn src.api.$mod:app" 2>/dev/null); [ -z "$n" ] && n=0
  [ "$n" -ne 1 ] && echo "[3db] WARN: $mod 进程数=$n（期望 1）"
done
_stale_procs=0
_btime=$(awk '/^btime/{print $2}' /proc/stat 2>/dev/null || echo 0)
for pair in "mgmt:grape_server" "event:grape_event_server" "worker:grape_worker_server" "insight:grape_insight_server"; do
  _role=${pair%%:*}; _mod=${pair##*:}
  _pid=$(pgrep -f "uvicorn src.api.$_mod:app" 2>/dev/null | head -1)
  [ -z "$_pid" ] && continue
  _ticks=$(awk '{print $22}' "/proc/$_pid/stat" 2>/dev/null || echo "")
  [ -z "$_ticks" ] && continue
  _started=$(( _btime + _ticks / 100 ))
  if [ "$_started" -lt "$((_DEPLOY_T0 - 5))" ]; then
    echo "[3db] ERROR: $_role pid=$_pid 启动于 $(date -d @$_started '+%H:%M:%S')，早于本次部署起点 $(date -d @$_DEPLOY_T0 '+%H:%M:%S') —— 进程没被重启，仍在跑旧代码"
    _stale_procs=1
  fi
done
if [ "$_stale_procs" -ne 0 ]; then
  echo "[3db] FAIL: 有进程未随本次部署重启（见上），代码未生效"
  exit 1
fi
if [ "${_unhealthy:-0}" -ne 0 ]; then
  echo "[3db] FAIL: 有角色重启一次后仍未就绪（见上方 status）" >&2
  exit 1
fi

for pid in $(pgrep -f "python.*-m src.domains.runtime.engine.agent" 2>/dev/null); do
  _cwd=$(readlink "/proc/$pid/cwd" 2>/dev/null || echo "")
  _argv0=$(tr '\0' '\n' < "/proc/$pid/cmdline" 2>/dev/null | head -1)
  case "$_cwd" in
    "$REPO"|"$REPO"/*|*grape-new-version2*) : ;;
    *)
      echo "[3db] WARN: agent pid=$pid 工作目录不在部署目录：$_cwd（旧代码残留，会抢任务但不执行）"
      ;;
  esac
done