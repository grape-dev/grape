#!/usr/bin/env bash
set -euo pipefail

unset PYTHONPATH
unset PYTHONHOME


_SED_ESCAPE_BRE='s/[.[\*^$]/\\&/g'

TOKEN="${TOKEN:-}"
SERVER=""
DEVICE=""
INSTALL_DIR=""
ROOT_MODE=0
SERVICE_NAME_ARG="${SERVICE_NAME:-}"
_DIR_ARG_EXPLICIT=0

while [ $# -gt 0 ]; do
  case "$1" in
    --token)   TOKEN="$2"; shift 2 ;;
    --server)  SERVER="$2"; shift 2 ;;
    --device)  DEVICE="$2"; shift 2 ;;
    --dir)     INSTALL_DIR="$2"; _DIR_ARG_EXPLICIT=1; shift 2 ;;
    --service-name) SERVICE_NAME_ARG="$2"; shift 2 ;;
    --root)    ROOT_MODE=1; shift ;;
    --type|--platform)
      echo "[install-worker] Error: $1 removed (credential form is derived from server whoami) -- use: --token <rta_...> --server <url> [--device name] [--dir install-dir] [--engine auto|opencode|hermes|none] [--root]" >&2; exit 1 ;;
    --*=*) echo "[install-worker] Error: equals-form not supported ($1) -- use space separation: ${1%%=*} <value>" >&2; exit 1 ;;
    *) echo "Unknown argument: $1"; echo "Usage: --token <rta_...> [--server URL] [--device name] [--engine auto|opencode|hermes|none] [--root] (arguments use space separation, no --x=y)"; exit 1 ;;
  esac
done
log() { echo "[install-worker] $*"; }
fail() { echo "[install-worker] Error: $*" >&2; exit 1; }



if [ -z "$TOKEN" ]; then
  fail "Missing --token (rta_ credential, generated on the controller WebUI Workers page)"
fi
if [ "$(id -u)" = "0" ]; then
  ROOT_MODE=1
fi
if [ -z "$SERVER" ]; then
  SERVER="https://grape.example.com"
  log "No --server given, using default $SERVER (add --server https://<your-controller> if wrong)"
fi
SERVER="${SERVER%/}"
if [ -z "$DEVICE" ]; then
  _host_raw=""
  if command -v hostname >/dev/null 2>&1; then
    _host_raw="$(hostname 2>/dev/null || true)"
  fi
  if [ -z "$_host_raw" ] && [ -r /proc/sys/kernel/hostname ]; then
    _host_raw="$(cat /proc/sys/kernel/hostname 2>/dev/null || true)"
  fi
  if [ -z "$_host_raw" ]; then
    _host_raw="$(uname -n 2>/dev/null || true)"
  fi
  if [ -z "$_host_raw" ] && command -v python3 >/dev/null 2>&1; then
    _host_raw="$(python3 -c 'import socket;print(socket.gethostname())' 2>/dev/null || true)"
  fi
  if [ -z "$_host_raw" ]; then
    _host_raw="worker-$(date +%s 2>/dev/null || echo 0)"
  fi
  _host_slug="$(printf '%s' "$_host_raw" | tr 'A-Z' 'a-z' 2>/dev/null || true)"
  _host_slug="$(printf '%s' "$_host_slug" | sed 's/[^a-z0-9]/-/g; s/^-*//; s/-*$//' 2>/dev/null || true)"
  if [ -z "$_host_slug" ]; then
    _host_slug="unknown"
  fi
  DEVICE="worker-$_host_slug"
fi

_whoami_json=""
_whoami_code=""
_whoami_retry=""
if command -v curl >/dev/null 2>&1; then
  _whoami_body="$(mktemp 2>/dev/null || echo "/tmp/grape-worker-whoami-$$")"
  _whoami_code="$(curl -sS --connect-timeout 15 --max-time 30 -o "$_whoami_body" \
    -w '%{http_code}' -H "Authorization: Bearer $TOKEN" \
    "$SERVER/api/runtime/whoami" 2>/dev/null || true)"
  _whoami_json="$(cat "$_whoami_body" 2>/dev/null || true)"
  rm -f "$_whoami_body"
  _whoami_retry="$(printf '%s' "$_whoami_json" \
    | sed -n 's/.*"retry_after"[[:space:]]*:[[:space:]]*\([0-9][0-9]*\).*/\1/p' | head -1)"
fi
if [ -z "$_whoami_json" ] || ! printf '%s' "$_whoami_json" | grep -q '"credential_id"'; then
  case "$_whoami_code" in
    429)
      fail "Controller is rate-limiting this host's address (HTTP 429 on $SERVER/api/runtime/whoami, auth-failure budget)${_whoami_retry:+ -- retry after ${_whoami_retry}s}; this is NOT a credential problem -- stop the stale worker/credential on the controller or wait out the ban" ;;
    401|403)
      fail "Credential invalid or revoked (HTTP $_whoami_code from $SERVER/api/runtime/whoami) -- regenerate the credential on the controller WebUI and retry" ;;
    ""|000)
      fail "whoami unreachable at $SERVER/api/runtime/whoami (no HTTP response) -- this machine cannot reach that controller address; check the --server value handed to the install task, network route and security group, then retry" ;;
    *)
      fail "whoami failed with HTTP $_whoami_code on $SERVER/api/runtime/whoami -- body: $(printf '%s' "$_whoami_json" | head -c 200)" ;;
  esac
fi
CRED_TYPE="$(printf '%s' "$_whoami_json" | sed -n 's/.*"cred_type"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
PLATFORM="$(printf '%s' "$_whoami_json" | sed -n 's/.*"platform"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
CRED_ID="$(printf '%s' "$_whoami_json" | sed -n 's/.*"credential_id"[[:space:]]*:[[:space:]]*\([0-9]*\).*/\1/p')"
if [ "$CRED_TYPE" != "worker" ] && [ "$CRED_TYPE" != "sandbox" ]; then
  fail "whoami returned invalid cred_type: '$CRED_TYPE' (only worker/sandbox supported)"
fi
if [ "$CRED_TYPE" = "sandbox" ] && [ -z "$PLATFORM" ]; then
  fail "whoami returned sandbox credential but platform is empty (server data abnormal)"
fi
CRED_UID="$(printf '%s' "$_whoami_json" | sed -n 's/.*"credential_uid"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
CRED_KEY="$(printf '%s' "$CRED_UID" | cut -c1-8)"
WORKER_MODULE="src.domains.runtime.engine.agent"
[ "$CRED_TYPE" = "sandbox" ] && WORKER_MODULE="src.domains.runtime.engine.cloud_worker"
SERVICE_NAME=""
REGISTER_LOG="RuntimeAgent registered"
if [ "$CRED_TYPE" = "sandbox" ]; then
  SERVICE_NAME="sandbox-worker-$CRED_KEY"
  REGISTER_LOG="cloud_worker registered"
fi
WORKER_MODULE_ESC="$(printf '%s' "$WORKER_MODULE" | sed 's/\./\\./g')"
WORKER_MODULE_PAT="${WORKER_MODULE_ESC}"'( |$)'

_AGENT_START_POLL_MAX=15
_AGENT_START_POLL_INTERVAL=1

if [ "$CRED_TYPE" = "sandbox" ]; then
  if [ -n "$INSTALL_DIR" ]; then
    :
  elif [ "$ROOT_MODE" = "1" ]; then
    INSTALL_DIR="/opt/grape-cw/$CRED_KEY"
  else
    INSTALL_DIR="$HOME/grape-cw/$CRED_KEY"
  fi
else
  if [ -z "$INSTALL_DIR" ]; then
    if [ "$ROOT_MODE" = "1" ]; then
      INSTALL_DIR="/opt/grape"
    else
      INSTALL_DIR="$HOME/grape"
    fi
  fi
fi
INSTALL_DIR="${INSTALL_DIR%/}"
VENV="$INSTALL_DIR/.venv"

if [ "$CRED_TYPE" = "sandbox" ]; then
  CFG_DIR="$INSTALL_DIR/etc"
else
  _norm_dir() { realpath -m -- "$1" 2>/dev/null || printf '%s' "$1"; }
  _DEFAULT_DIR="/opt/grape"
  [ "$ROOT_MODE" != "1" ] && _DEFAULT_DIR="$HOME/grape"
  if [ "$(_norm_dir "$INSTALL_DIR")" != "$(_norm_dir "$_DEFAULT_DIR")" ]; then
    CFG_DIR="$INSTALL_DIR/etc"
    log "Config dir: $CFG_DIR (custom install dir, instance-private)"
  elif [ "$_DIR_ARG_EXPLICIT" = "1" ]; then
    log "Config dir stays shared ($_DEFAULT_DIR mode) although --dir was passed explicitly"
  fi
  if [ -z "${CFG_DIR:-}" ]; then
    if [ "$ROOT_MODE" = "1" ]; then
      CFG_DIR="/etc/grape"
    else
      CFG_DIR="$HOME/.grape"
    fi
  fi
fi
CFG_DIR_FACT="${CFG_DIR}"
if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ]; then
  export GRAPE_WORKER_CONFIG_DIR="$CFG_DIR_FACT"
fi
START_SCRIPT="$INSTALL_DIR/start-worker.sh"
ENV_FILE="$CFG_DIR/runtime.env"
VERSION_FILE="$CFG_DIR/worker.version"

regex_escape_path() {
  printf '%s' "$1" | sed 's/[][\\{}().*^$+?|]/\\&/g'
}
if [ -z "${WORKER_INSTANCE_KEY:-}" ]; then
  if [ "$CRED_TYPE" = "sandbox" ]; then
    WORKER_INSTANCE_KEY="sandbox-${CRED_KEY:-$(printf '%s' "$INSTALL_DIR" | cksum | awk '{print $1}')}"
  else
    WORKER_INSTANCE_KEY="$(printf '%s' "$INSTALL_DIR" | cksum | awk '{print $1}')"
  fi
fi
_default_service_name() {
  if [ "$CRED_TYPE" = "sandbox" ]; then
    echo "sandbox-worker-${CRED_KEY}"
    return 0
  fi
  if [ -f /etc/systemd/system/runtime-agent.service ] \
     && grep -qxF "WorkingDirectory=$INSTALL_DIR" /etc/systemd/system/runtime-agent.service 2>/dev/null; then
    echo "runtime-agent"
    return 0
  fi
  echo "runtime-agent-${WORKER_INSTANCE_KEY}"
}
SERVICE_NAME="${SERVICE_NAME_ARG:-${GRAPE_WORKER_SERVICE_UNIT_NAME:-$(_default_service_name)}}"
case "$SERVICE_NAME" in
  *[!A-Za-z0-9_.-]*) fail "invalid --service-name '$SERVICE_NAME': only [A-Za-z0-9_.-] characters are allowed" ;;
esac
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"

REGISTRY_DIR="${GRAPE_WORKER_REGISTRY_DIR:-}"
REGISTRY_LOCK="${GRAPE_WORKER_REGISTRY_LOCK:-}"
_registry_paths() {
  if [ -n "$REGISTRY_DIR" ] && [ -n "$REGISTRY_LOCK" ]; then
    mkdir -p "$REGISTRY_DIR" 2>/dev/null || true
    return 0
  fi
  if mkdir -p /run/grape/worker-instances 2>/dev/null && : >> /run/grape/worker-registry.lock 2>/dev/null; then
    REGISTRY_DIR="/run/grape/worker-instances"
    REGISTRY_LOCK="/run/grape/worker-registry.lock"
    return 0
  fi
  _uid="$(id -u)"
  if mkdir -p "${XDG_RUNTIME_DIR:-${TMPDIR:-/tmp}}/grape-worker-instances-$_uid" 2>/dev/null; then
    REGISTRY_DIR="${XDG_RUNTIME_DIR:-${TMPDIR:-/tmp}}/grape-worker-instances-$_uid"
    REGISTRY_LOCK="${REGISTRY_DIR%/}/../grape-worker-registry-$_uid.lock"
    chmod 700 "$REGISTRY_DIR" 2>/dev/null || true
    : >> "$REGISTRY_LOCK" 2>/dev/null || true
    return 0
  fi
  REGISTRY_DIR="$INSTALL_DIR/data/worker-instances"
  REGISTRY_LOCK="$INSTALL_DIR/data/worker-registry.lock"
  mkdir -p "$REGISTRY_DIR" 2>/dev/null || true
  : >> "$REGISTRY_LOCK" 2>/dev/null || true
  log "Warning: no shared registry dir writable, instance registry falls back to $REGISTRY_DIR (cross-instance exclusion is weaker)"
}
_registry_acquire() {
  _registry_paths
  if ( : >>"$REGISTRY_LOCK" ) 2>/dev/null; then
    exec 9>>"$REGISTRY_LOCK"
    _REGISTRY_LOCK_OPEN=1
    flock -w 15 9 2>/dev/null || log "Warning: could not lock $REGISTRY_LOCK within 15s, continuing"
    _registry_prune
  else
    _REGISTRY_LOCK_OPEN=0
    log "Warning: registry lock not writable ($REGISTRY_LOCK), continuing without cross-instance lock"
  fi
}
_registry_release() {
  if [ "${_REGISTRY_LOCK_OPEN:-0}" = "1" ] && [ -e "/proc/self/fd/9" ]; then
    flock -u 9 2>/dev/null || true
    exec 9>&-
  fi
  _REGISTRY_LOCK_OPEN=0
}
_reg_field() { sed -n "s/^$2=//p" "$1" 2>/dev/null | head -1; }
_reg_pid_alive() { [ -n "${1:-}" ] && kill -0 "$1" 2>/dev/null; }
_registry_prune() {
  for _f in "$REGISTRY_DIR"/*.registry; do
    [ -f "$_f" ] || continue
    _p="$(_reg_field "$_f" pid)"
    if ! _reg_pid_alive "$_p"; then
      rm -f "$_f" 2>/dev/null || true
    fi
  done
}
registry_guard() {
  _registry_acquire
  _conflict=""
  for _f in "$REGISTRY_DIR"/*.registry; do
    [ -f "$_f" ] || continue
    _dir="$(_reg_field "$_f" install_dir)"
    [ "$_dir" = "$INSTALL_DIR" ] && continue
    _unit="$(_reg_field "$_f" unit)"
    if [ -n "$_unit" ] && [ "$_unit" = "$SERVICE_NAME" ]; then
      _conflict="$_f"
      break
    fi
  done
  if [ -n "$_conflict" ]; then
    log "!!! Live worker instance already owns this identity: $(tr '\n' ' ' < "$_conflict")"
    log "!!! Refusing to stop/restart it. Use --service-name or a different --dir for a second worker."
    _registry_release
    fail "Instance conflict: unit $SERVICE_NAME belongs to install dir $(_reg_field "$_conflict" install_dir)"
  fi
  _registry_release
  return 0
}
registry_register() {
  _registry_acquire
  mkdir -p "$REGISTRY_DIR" 2>/dev/null || true
  cat > "$REGISTRY_DIR/${CRED_TYPE}-${WORKER_INSTANCE_KEY}.registry" <<EOF
unit=$SERVICE_NAME
install_dir=$INSTALL_DIR
module=$WORKER_MODULE
cred_type=$CRED_TYPE
pid=${1:-}
updated_at=$(date +%s)
EOF
  _registry_release
}
registry_clear() {
  _registry_paths
  rm -f "$REGISTRY_DIR/${CRED_TYPE}-${WORKER_INSTANCE_KEY}.registry" 2>/dev/null || true
}

_has_systemd() {
  [ "$(ps -p 1 -o comm= 2>/dev/null | tr -d ' ')" = "systemd" ] && command -v systemctl >/dev/null 2>&1
}

DAEMON_PIDFILE="$INSTALL_DIR/data/worker.pid"
AGENT_PIDFILE="$INSTALL_DIR/data/worker.agent.pid"

_pid_is_own() {
  _pid="${1:-}"
  [ -n "$_pid" ] && [ -r "/proc/$_pid/cmdline" ] || return 1
  _cmdline="$(tr '\0' ' ' < "/proc/$_pid/cmdline" 2>/dev/null || true)"
  case "$_cmdline" in
    "$VENV/bin/python"*) return 0 ;;
    "$VENV/bin/python3"*) return 0 ;;
    *"$START_SCRIPT"*) return 0 ;;
  esac
  return 1
}
_stop_pidfile() {
  _pf="${1:-}"
  [ -f "$_pf" ] || return 0
  _p="$(head -1 "$_pf" 2>/dev/null | tr -dc '0-9' || true)"
  if [ -n "$_p" ] && _pid_is_own "$_p"; then
    kill "$_p" 2>/dev/null || true
    _n=0
    while [ "$_n" -lt 10 ] && kill -0 "$_p" 2>/dev/null; do
      sleep 1
      _n=$((_n + 1))
    done
    if _pid_is_own "$_p"; then
      kill -9 "$_p" 2>/dev/null || true
    fi
  fi
  rm -f "$_pf" 2>/dev/null || true
}
_kill_pids_matching() {
  _kpat="${1:-}"
  _ksig="${2:-TERM}"
  [ -n "$_kpat" ] || return 0
  for _kp in $(pgrep -f "$_kpat" 2>/dev/null || true); do
    [ "$_kp" = "$$" ] && continue
    [ "$_kp" = "$PPID" ] && continue
    kill "-$_ksig" "$_kp" 2>/dev/null || true
  done
}
stop_own_worker() {
  log "Stopping this instance only (unit=${SERVICE_NAME}, dir=$INSTALL_DIR)"
  registry_clear
  if [ "$ROOT_MODE" = "1" ] && _has_systemd && [ -f "$SERVICE_FILE" ]; then
    systemctl stop "$SERVICE_NAME" >/dev/null 2>&1 || true
    rm -f "$AGENT_PIDFILE" "$DAEMON_PIDFILE" 2>/dev/null || true
    sleep 1
  fi
  _stop_pidfile "$AGENT_PIDFILE"
  _stop_pidfile "$DAEMON_PIDFILE"
  _venv_pat="$(regex_escape_path "$VENV/bin/python")"
  _kill_pids_matching "${_venv_pat}.*-m ${WORKER_MODULE_PAT}"
  _start_pat="$(regex_escape_path "$START_SCRIPT")"
  _kill_pids_matching "$_start_pat"
  if pgrep -f "${_venv_pat}.*-m ${WORKER_MODULE_PAT}" >/dev/null 2>&1; then
    sleep 2
    _kill_pids_matching "${_venv_pat}.*-m ${WORKER_MODULE_PAT}" KILL
  fi
  sleep 1
}
own_agent_pids() {
  _venv_pat="$(regex_escape_path "$VENV/bin/python")"
  pgrep -f "${_venv_pat}.*-m ${WORKER_MODULE_PAT}" 2>/dev/null || true
}

TARGET_ARCH="$(uname -m)"
case "$TARGET_ARCH" in
  x86_64|amd64) TARGET_ARCH="x86_64" ;;
  aarch64|arm64) TARGET_ARCH="aarch64" ;;
esac
CACHE_ARCH_TAG="$TARGET_ARCH"
case "$TARGET_ARCH" in
  x86_64) CACHE_ARCH_TAG="x86-64" ;;
  aarch64) CACHE_ARCH_TAG="aarch64" ;;
  *) CACHE_ARCH_TAG="unknown" ;;
esac

log "Install dir: $INSTALL_DIR | Device: $DEVICE | Controller: $SERVER | Arch: $TARGET_ARCH | Mode: $([ "$ROOT_MODE" = 1 ] && echo root/systemd || echo user/nohup)"

pick_python() {
  for py in python3.12 python3.11 python3.10 python3 python; do
    if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
      echo "$py"; return 0
    fi
  done
  if command -v py >/dev/null 2>&1; then
    _py_exe="$(py -3 -c 'import sys; print(sys.executable)' 2>/dev/null || true)"
    _py_exe="${_py_exe%$'\r'}"
    if [ -n "$_py_exe" ] && "$_py_exe" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
      echo "$_py_exe"; return 0
    fi
  fi
  return 1
}
PY=""
_PY_SYSTEM="$(pick_python || true)"
if [ -z "$_PY_SYSTEM" ]; then
  log "No system Python>=3.10 found; bundled interpreter will be used (auto-detected after extraction)"
fi

PKG_URL="$SERVER/api/runtime/grape-worker.tar.gz"
_shell_path() {
  case "$(uname -s 2>/dev/null || true)" in
    *MINGW*|*MSYS*|*CYGWIN*)
      if command -v cygpath >/dev/null 2>&1; then cygpath -u "$1" 2>/dev/null || printf '%s' "$1"; return 0; fi ;;
  esac
  printf '%s' "$1"
}
TMP_BASE="$(_shell_path "${TMPDIR:-${TEMP:-${TMP:-${TASK_TMPDIR:-/tmp}}}}")"
mkdir -p "$TMP_BASE" 2>/dev/null || TMP_BASE="$(mktemp -d 2>/dev/null || printf '%s' "${TMPDIR:-/tmp}")"
TMP_PKG="$TMP_BASE/grape-worker-$$.tar.gz"
log "Downloading worker package: $PKG_URL"
if ! curl -fsSL --connect-timeout 15 "$PKG_URL" -o "$TMP_PKG"; then
  rm -f "$TMP_PKG"
  fail "Failed to download worker package: $PKG_URL (check controller address / network reachability)"
fi
if ! gzip -t "$TMP_PKG" 2>/dev/null; then
  rm -f "$TMP_PKG"
  fail "Downloaded package corrupted (gzip check failed), please retry"
fi

mkdir -p "$INSTALL_DIR"
_upgrade_backup_dir="$INSTALL_DIR/.upgrade-backup"
if [ -d "$INSTALL_DIR/src" ]; then
  rm -rf "$_upgrade_backup_dir"
  mkdir -p "$_upgrade_backup_dir"
  cp -a "$INSTALL_DIR/src" "$_upgrade_backup_dir/src" 2>/dev/null || true
  [ -f "$INSTALL_DIR/VERSION" ] && cp -a "$INSTALL_DIR/VERSION" "$_upgrade_backup_dir/VERSION" 2>/dev/null || true
  log "Current code backed up to $_upgrade_backup_dir (auto-rollback on upgrade failure)"
fi
log "Extracting worker package to $INSTALL_DIR"
tar -xzf "$TMP_PKG" -C "$INSTALL_DIR" --strip-components=1 || fail "Failed to extract worker package"
if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ] && [ ! -f "$INSTALL_DIR/VERSION" ]; then
  log "Warning: $INSTALL_DIR has no VERSION after extraction; worker-side config_dir falls back to the shared path until VERSION is laid down"
fi

if [ -f "$INSTALL_DIR/src/domains/runtime/engine/agent.py" ] && [ -d "$INSTALL_DIR/src" ]; then
  for _legacy_dir in "$INSTALL_DIR/src"/*; do
    [ -d "$_legacy_dir" ] || continue
    _legacy_name=$(basename "$_legacy_dir")
    case "$_legacy_name" in
      api|domains|kernel|runtime) continue ;;
    esac
    rm -rf "$_legacy_dir" && log "Removed legacy module dir: src/$_legacy_name"
  done

  _rt_dir="$INSTALL_DIR/src/runtime"
  if [ -d "$_rt_dir" ]; then
    _shim_stage=$(mktemp -d)
    _shim_ok=1
    for _shim in __init__.py agent.py cloud_worker.py; do
      tar -xzf "$TMP_PKG" -C "$_shim_stage" --strip-components=2 \
          "grape-worker/src/runtime/$_shim" 2>/dev/null || _shim_ok=0
    done
    if [ "$_shim_ok" = "1" ] && [ -f "$_shim_stage/runtime/agent.py" ]; then
      rm -rf "$_rt_dir"
      mkdir -p "$_rt_dir"
      cp -f "$_shim_stage"/runtime/* "$_rt_dir"/ 2>/dev/null || true
      log "Restored legacy entry shim: src/runtime (agent.py/cloud_worker.py)"
    else
      log "Warning: package has no complete src/runtime shim; kept existing dir as-is"
    fi
    rm -rf "$_shim_stage"
  fi
fi
rm -f "$TMP_PKG"

_smoke_check() {
[ -x "$VENV/bin/python" ] || return 0
  if _smoke_err="$("$VENV/bin/python" - "$INSTALL_DIR" 2>&1 <<'PY'
import importlib
import sys

install_dir = sys.argv[1]
sys.path.insert(0, install_dir)
modules = (
    "src.kernel.config",
    "src.kernel.lock",                       # branch_guard 租约依赖（Issue #2028）
    "src.lock",                              # 存量别名入口（老导入方，Issue #2292）
    "src.kernel.session_manager",
    "src.domains.runtime.engine.agent",
    "src.domains.runtime.engine.branch_guard",
    "src.domains.runtime.vcs.api_client",    # PR 查询依赖（Issue #2923）
    "src.kernel.otel",                       # worker 侧埋点依赖（零第三方依赖，canonical 入口）
)
missing = []
for name in modules:
    try:
        importlib.import_module(name)
    except Exception as exc:
        missing.append("%s (%s: %s)" % (name, exc.__class__.__name__, exc))
if missing:
    print("; ".join(missing))
    raise SystemExit(1)
PY
  )"; then
    log "New code import smoke check passed"
    _version_consistency_check
    return 0
  else

    log "!!! New code import smoke check failed: $_smoke_err"
    log "!!! Upgrade rejected (old code untouched, worker keeps running the current version) -- please report this log to the controller maintainer"
    log "!!! Fix: the downloaded package is incomplete (missing src/kernel/lock.py, src/domains/runtime/engine/branch_guard.py or src/kernel/otel.py). Re-run install-worker.sh to fetch a rebuilt package, and report the missing module above to the controller maintainer."
    return 1
  fi
}

_version_consistency_check() {
  [ -f "$INSTALL_DIR/VERSION" ] || return 0
  _pkg_ver="$(cat "$INSTALL_DIR/VERSION" 2>/dev/null || true)"
  _rt_ver="$("$VENV/bin/python" - "$INSTALL_DIR" 2>/dev/null <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from src.kernel.worker_package import worker_code_version
print(worker_code_version())
PY
)" || _rt_ver=""
  if [ -z "$_pkg_ver" ] || [ -z "$_rt_ver" ]; then
    log "Warning: worker version consistency check skipped (version unavailable)"
  elif [ "$_pkg_ver" != "$_rt_ver" ]; then
    log "Warning: worker package VERSION ($_pkg_ver) != runtime src fingerprint ($_rt_ver); package may be stale or modified in place, please reinstall a fresh package"
  else
    log "Worker package and runtime src version match ($_pkg_ver)"
  fi
}

_start_check() {
  [ -x "$VENV/bin/python" ] || return 0
  ( cd "$INSTALL_DIR" && "$VENV/bin/python" -m src.domains.runtime.engine.agent --self-check >/tmp/.grape-self-check.$$ 2>&1 )
  _sc_rc=$?
  if [ "$_sc_rc" -eq 0 ]; then
    log "New code startup self-check passed: $(tail -1 /tmp/.grape-self-check.$$ 2>/dev/null)"
    rm -f /tmp/.grape-self-check.$$
    return 0
  fi
  log "!!! New code startup self-check failed (exit $_sc_rc): $(tail -1 /tmp/.grape-self-check.$$ 2>/dev/null)"
  log "!!! Upgrade rejected (old code untouched, worker keeps running the current version)"
  rm -f /tmp/.grape-self-check.$$
  return 1
}
_start_check || fail "New worker code cannot start (startup self-check failed); upgrade aborted, old code untouched"

rollback_reason_label() {
  case "${1:-start_failed}" in
    registration_timeout) printf 'registration timed out\n' ;;
    process_failed) printf 'process exited before registration\n' ;;
    *) printf 'failed to start\n' ;;
  esac
}

restore_upgrade_backup() {
  _mode="${1:-nohup}"
  _reason="${2:-start_failed}"
  log "!!! New agent $(rollback_reason_label "$_reason"), rolling back to pre-upgrade code and restarting the old agent !!!"
  if [ ! -d "$_upgrade_backup_dir/src" ]; then
    if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
      log "No pre-upgrade backup (fresh install) -- nothing to roll back; new agent is ACTIVE, leaving it alone"
      return 0
    fi
    log "Rollback failed: no backup ($_upgrade_backup_dir missing) and service is NOT active -- manual intervention needed: journalctl -u $SERVICE_NAME"
    return 1
  fi
  rm -rf "$INSTALL_DIR/src"
  cp -a "$_upgrade_backup_dir/src" "$INSTALL_DIR/src"
  [ -f "$_upgrade_backup_dir/VERSION" ] && cp -a "$_upgrade_backup_dir/VERSION" "$INSTALL_DIR/VERSION"
  log "Restored old code ($(cat "$INSTALL_DIR/VERSION" 2>/dev/null || echo unknown))"
  if [ "$_mode" = "systemd" ]; then
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl restart "$SERVICE_NAME" >/dev/null 2>&1 || true
    if [ -n "${SERVICE_NAME:-}" ]; then
      _rb_pid="$(systemctl show "$SERVICE_NAME" --property=MainPID --value 2>/dev/null || true)"
      if [ -n "$_rb_pid" ]; then registry_register "$_rb_pid"; fi
    fi
  else
    stop_own_worker
    setsid nohup "$START_SCRIPT" >> "$INSTALL_DIR/data/worker.log" 2>&1 < /dev/null &
    disown 2>/dev/null || true
  fi
  sleep 5
  _rollback_pids="$(own_agent_pids)"
  if [ -n "$_rollback_pids" ]; then
    registry_register "$(printf '%s' "$_rollback_pids" | head -1)"
    log "Rollback OK: old agent restored and running"
    return 0
  fi
  log "Agent still not running after rollback -- worker offline, manual intervention needed (log: $INSTALL_DIR/data/worker.log / journalctl -u $SERVICE_NAME)"
  return 1
}

log_line_watermark() {
  local _f="${1:-}"
  if [ -n "$_f" ] && [ -f "$_f" ]; then
    awk 'END { printf "%d\n", NR }' "$_f" 2>/dev/null || printf '0\n'
  else
    printf '0\n'
  fi
}

log_registration_evidence() {
  printf '[install-worker] %s\n' "$*"
  printf '[install-worker] %s\n' "$*" >> "$INSTALL_DIR/data/registration-check.log" 2>/dev/null || true
  if command -v systemd-cat >/dev/null 2>&1; then
    printf '%s\n' "$*" | systemd-cat -t install-worker 2>/dev/null || true
  fi
}

wait_new_agent_alive() {
  local _before="${1:- }" _pat="${2:-}"
  local _mod="${3:-${WORKER_MODULE_PAT:-}}"
  [ -n "$_mod" ] || _mod='src\.domains\.runtime\.engine\.[a-z_]+( |$)'
  local _max="${_AGENT_START_POLL_MAX:-15}" _gap="${_AGENT_START_POLL_INTERVAL:-1}"
  local _alive="" _p _i
  for _i in $(seq 1 "$_max"); do
    for _p in $(pgrep -f "${_pat}.*-m ${_mod}" 2>/dev/null || true); do
      case "$_before" in
        *" $_p "*) : ;;
        *) _alive="$_p" ;;
      esac
      [ -n "$_alive" ] && break
    done
    [ -n "$_alive" ] && break
    sleep "$_gap"
  done
  [ -n "$_alive" ] || return 1
  printf '%s\n' "$_alive"
}

REG_WAIT_BASE_SECONDS=60
REG_WAIT_PER_ENGINE_SECONDS=15
REG_WAIT_MIN_SECONDS=90
REG_WAIT_MAX_SECONDS=300
REG_WAIT_DEFAULT_ENGINES=7
REG_WAIT_SANDBOX_SECONDS=240

_engine_count_probe() {
  if ! command -v timeout >/dev/null 2>&1; then
    return 1
  fi
  (
    cd "$INSTALL_DIR" || exit 1
    env -u PYTHONPATH -u PYTHONHOME timeout 20 "$VENV/bin/python" -c '
from src.domains.runtime.public import discover_backends
from src.domains.runtime.agents.executor import local_discovery_bypass
with local_discovery_bypass():
    rows = discover_backends()
print(sum(1 for b in rows if b.get("installed")))
' 2>/dev/null
  )
}

local_engine_count() {
  local _n
  _n="$(_engine_count_probe 2>/dev/null || true)"
  case "$_n" in
    ''|*[!0-9]*) _n="$REG_WAIT_DEFAULT_ENGINES" ;;
  esac
  printf '%s\n' "$_n"
}

reg_elapsed_seconds() {
  printf '%s\n' "$(( $(date +%s) - ${1:-0} ))"
}

compute_reg_wait_seconds() {
  local _n="${1:-}" _s
  case "$_n" in
    ''|*[!0-9]*) _n="$REG_WAIT_DEFAULT_ENGINES" ;;
  esac
  _s=$((REG_WAIT_BASE_SECONDS + _n * REG_WAIT_PER_ENGINE_SECONDS))
  if [ "$_s" -lt "$REG_WAIT_MIN_SECONDS" ]; then
    _s="$REG_WAIT_MIN_SECONDS"
  fi
  if [ "$_s" -gt "$REG_WAIT_MAX_SECONDS" ]; then
    _s="$REG_WAIT_MAX_SECONDS"
  fi
  printf '%s\n' "$_s"
}

reg_wait_seconds() {
  if [ "${CRED_TYPE:-}" = "sandbox" ]; then
    printf '%s\n' "$REG_WAIT_SANDBOX_SECONDS"
    return 0
  fi
  compute_reg_wait_seconds "$(local_engine_count)"
}

wait_runtime_registered() {
  local _f="${1:-}" _from="${2:-1}" _mark="${3:-${REGISTER_LOG:-RuntimeAgent registered}}"
  local _loops="${4:-${_reg_timeout_loops:-10}}" _pid="${5:-}" _i
  for _i in $(seq 1 "$_loops"); do
    if [ $((_i % 10)) -eq 0 ]; then
      log "waiting for worker registration... ($((_i * 3))s elapsed)"
    fi
    if tail -n "+${_from}" "$_f" 2>/dev/null | grep -q "$_mark"; then
      return 0
    fi
    if [ -n "$_pid" ] && ! kill -0 "$_pid" 2>/dev/null; then
      return 2
    fi
    if tail -n "+${_from}" "$_f" 2>/dev/null | grep -qE "Traceback \(most recent call last\)|CRITICAL: Worker crashed"; then
      return 3
    fi
    sleep 3
  done
  return 1
}

if [ -f "$INSTALL_DIR/SHA256SUMS" ]; then
  if ( cd "$INSTALL_DIR" && sed 's|  grape-worker/|  |' SHA256SUMS | sha256sum -c >/dev/null 2>&1 ); then
    log "Worker package content checksum verified (SHA256SUMS)"
  else
    log "Warning: package checksum mismatch, verify the source is trusted"
  fi
fi
mkdir -p "$CFG_DIR"
if [ -f "$INSTALL_DIR/VERSION" ]; then
  cp "$INSTALL_DIR/VERSION" "$VERSION_FILE" 2>/dev/null || true
  log "Worker version: $(cat "$VERSION_FILE" 2>/dev/null || echo unknown)"
fi

mkdir -p "$INSTALL_DIR/data"

_pick_bundled_python() {
  for _cand in "$INSTALL_DIR/python-$TARGET_ARCH/bin/python3" "$INSTALL_DIR/python/bin/python3"; do
    if [ -x "$_cand" ] && "$_cand" --version >/dev/null 2>&1; then
      echo "$_cand"
      return 0
    fi
  done
  return 1
}
if [ -z "$PY" ]; then
  _BUNDLED_PY="$(_pick_bundled_python || true)"
  if [ -n "$_BUNDLED_PY" ]; then
    PY="$_BUNDLED_PY"
    log "Using bundled Python (standalone, arch=$TARGET_ARCH, no system install needed)"
  else
    log "Warning: bundled Python for arch '$TARGET_ARCH' is missing or cannot run on this machine (arch mismatch or corrupted package)"
    log "Hint: install a system Python>=3.10 first (apt/yum install python3.12 python3.12-venv), then retry"
  fi
fi
if [ -z "$PY" ] && [ -n "$_PY_SYSTEM" ]; then
  PY="$_PY_SYSTEM"
  log "Warning: bundled Python unusable on this machine; falling back to system Python ($PY)." \
      "Offline wheels are built for the bundled interpreter version -- if dependency install fails, retry online or use a package matching this Python version"
fi
if [ -z "$PY" ]; then
  fail "Python>=3.10 not found; install a system Python>=3.10 first (apt/yum install python3.12 python3.12-venv) and retry, or re-download the install package from an upgraded controller (should contain python-$TARGET_ARCH/)"
fi
log "Using Python: $PY ($("$PY" --version 2>&1 | awk '{print $2}'))"

_venv_python_ok() { "$VENV/bin/python" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; }
_venv_pip_ok() { "$VENV/bin/python" -m pip --version >/dev/null 2>&1; }

if [ ! -x "$VENV/bin/python" ] || ! _venv_python_ok; then
  log "Creating venv ($PY)"
  rm -rf "$VENV"
  "$PY" -m venv "$VENV"
fi

PIP_CMD="$VENV/bin/pip"
if [ -x "$PIP_CMD" ] && _venv_pip_ok; then
  :
elif [ -x "$VENV/bin/pip3" ] && "$VENV/bin/python" -m pip3 --version >/dev/null 2>&1; then
  log "venv has no pip (but has pip3), using pip3 instead"
  PIP_CMD="$VENV/bin/pip3"
else
  log "venv pip not usable, starting 3-level self-repair..."
  log "  [1/3] trying ensurepip --upgrade..."
  if "$VENV/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 && _venv_pip_ok; then
    log "  ensurepip repair succeeded"
  else
    log "  [2/3] ensurepip did not help, trying get-pip.py..."
    if curl -fsSL https://bootstrap.pypa.io/get-pip.py | "$VENV/bin/python" >/dev/null 2>&1 && _venv_pip_ok; then
      log "  get-pip.py repair succeeded"
    else
      log "  [3/3] pip badly broken (site-packages damaged), rebuilding venv..."
      _saved_ver=""
      [ -f "$VERSION_FILE" ] && _saved_ver=$(cat "$VERSION_FILE" 2>/dev/null || true)
      rm -rf "$VENV"
      "$PY" -m venv "$VENV"
      "$VENV/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 || \
        curl -fsSL https://bootstrap.pypa.io/get-pip.py | "$VENV/bin/python" >/dev/null 2>&1 || true
      [ -n "$_saved_ver" ] && echo "$_saved_ver" > "$VERSION_FILE" 2>/dev/null || true
      if _venv_pip_ok; then
        log "  venv rebuilt, pip restored"
      else
        fail "All 3 venv self-repair levels failed, pip still unusable. Manually remove $VENV and retry, or install the python3-venv package"
      fi
    fi
  fi
  if [ ! -x "$PIP_CMD" ] && [ -x "$VENV/bin/pip3" ]; then
    PIP_CMD="$VENV/bin/pip3"
  fi
fi
WORKER_DEPS="aiohttp bcrypt click httpx cubesandbox devbox-sdk requests cryptography fastapi pyyaml pymysql dbutils prometheus-client ruff"
if [ -f "$INSTALL_DIR/pyproject.toml" ]; then
  PIP_INDEX="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"
  if [ -d "$INSTALL_DIR/wheels" ] && ls "$INSTALL_DIR/wheels"/*.whl >/dev/null 2>&1; then
    log "Installing deps offline (bundled wheels: $(ls "$INSTALL_DIR/wheels"/*.whl | wc -l) files, no network needed)"
    if "$PIP_CMD" install --quiet --no-index --find-links "$INSTALL_DIR/wheels" \
        $WORKER_DEPS; then
      log "Deps installed offline (wheels auto-matched to arch $TARGET_ARCH by pip)"
    else
      log "Offline install failed (platform wheel not bundled or python version mismatch), falling back to online..."
      if ! "$PIP_CMD" install --quiet -i "$PIP_INDEX" --retries 3 --timeout 30 \
          $WORKER_DEPS; then
        log "Dependency install failed. Check network and retry, or specify a reachable mirror:"
        log "  PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple bash -c 'curl -fsSL $SERVER/api/runtime/install | bash -s -- --token <token> --server $SERVER'"
        fail "Dependency install failed (worker cannot start without aiohttp): retry this install command, or set PIP_INDEX_URL to a reachable pip mirror"
      fi
    fi
  else
    log "Installing deps online (mirror: $PIP_INDEX, first run takes minutes)"
    if ! "$PIP_CMD" install --quiet -i "$PIP_INDEX" --retries 3 --timeout 30 \
        $WORKER_DEPS; then
      fail "Dependency install failed (worker cannot start without aiohttp): retry this install command, or set PIP_INDEX_URL to a reachable pip mirror"
    fi
    log "Installed dependency versions:"
    "$PIP_CMD" list --format=freeze 2>/dev/null | grep -iE '^(aiohttp|bcrypt|click|httpx|cubesandbox|requests|cryptography|fastapi|grape)==?' | sed 's/^/    /' || true
  fi
fi

_smoke_check || fail "New worker package import smoke check failed (bad package); install/upgrade aborted, old code untouched"

_install_grape_online() {
  "$PIP_CMD" install -q --no-cache-dir \
      git+https://gitcode.com/grape-dev/grape-cli.git 2>/dev/null \
    && chmod +x "$VENV/bin/grape" 2>/dev/null || true \
    && log "grape CLI installed (online): $VENV/bin/grape" \
    || log "Warning: grape-cli online install failed, no `grape` inside agent yet; worker runs fine without it"; return 0
}
if ls "$INSTALL_DIR/wheels"/grape*.whl >/dev/null 2>&1; then
  if "$PIP_CMD" install -q --no-index --find-links "$INSTALL_DIR/wheels" grape_cli 2>/dev/null; then
    chmod +x "$VENV/bin/grape" 2>/dev/null || true
    log "grape CLI installed (offline wheel, bundled): $VENV/bin/grape"
  else
    log "Warning: offline grape wheel install failed, falling back to online..."
    _install_grape_online
  fi
else
  _install_grape_online
fi

GRAPE_ENTRY="$VENV/bin/grape"
GRAPE_REAL_ENTRY="$VENV/bin/grape-real"
GRAPE_WRAPPER_MARK="grape-env-wrapper (Issue #4479)"
_install_grape_env_wrapper() {
  [ -f "$GRAPE_ENTRY" ] || return 0
  if grep -q "$GRAPE_WRAPPER_MARK" "$GRAPE_ENTRY" 2>/dev/null; then
    [ -x "$GRAPE_REAL_ENTRY" ] || { log "Warning: $GRAPE_REAL_ENTRY missing while wrapper present; reinstalling grape CLI entry"; return 1; }
    return 0
  fi
  mv -f "$GRAPE_ENTRY" "$GRAPE_REAL_ENTRY" || return 1
  if ! cat > "$GRAPE_ENTRY" <<EOF
unset PYTHONHOME PYTHONPATH
exec "$VENV/bin/python" "$GRAPE_REAL_ENTRY" "\$@"
EOF
  then
    mv -f "$GRAPE_REAL_ENTRY" "$GRAPE_ENTRY" 2>/dev/null || true
    log "Warning: failed to write grape env wrapper at $GRAPE_ENTRY"
    return 1
  fi
  chmod +x "$GRAPE_ENTRY" 2>/dev/null || true
  log "grape CLI env wrapper installed: $GRAPE_ENTRY -> $GRAPE_REAL_ENTRY (strips PYTHONHOME/PYTHONPATH)"
  return 0
}
if ! _install_grape_env_wrapper; then
  log "Warning: grape CLI env wrapper unavailable; if the venv gets a foreign PYTHONHOME, grape will crash with SRE module mismatch (see #4479)"
fi

_mismatched_python_home() {
  _venv_ver="$("$VENV/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null || true)"
  for _cand in /usr /usr/local /opt/python /opt/local; do
    for _std in "$_cand"/lib/python3.*; do
      [ -d "$_std" ] || continue
      _ver="$(basename "$_std" 2>/dev/null | sed 's/^python//')"
      [ -n "$_ver" ] || continue
      [ "$_ver" = "$_venv_ver" ] && continue
      printf '%s\n' "$_cand"
      return 0
    done
  done
  return 1
}
if [ -x "$VENV/bin/grape" ]; then
  _smoke_home="$(_mismatched_python_home || true)"
  if [ -n "$_smoke_home" ]; then
    if _cli_smoke_out="$(cd "$INSTALL_DIR" && PYTHONPATH=/app PYTHONHOME="$_smoke_home" "$VENV/bin/grape" --version 2>&1)"; then
      log "CLI smoke check passed (PYTHONPATH=/app PYTHONHOME=$_smoke_home): $_cli_smoke_out"
    else
      log "Warning: CLI smoke check failed (PYTHONPATH=/app PYTHONHOME=$_smoke_home): $_cli_smoke_out"
      log "Warning: verify '$VENV/bin/grape --version' after install; inherited PYTHONHOME/PYTHONPATH must not shadow the venv (see #4479 / #2790)"
    fi
  elif _cli_smoke_out="$(cd "$INSTALL_DIR" && PYTHONPATH=/app "$VENV/bin/grape" --version 2>&1)"; then
    log "CLI smoke check passed (PYTHONPATH=/app): $_cli_smoke_out"
  else
    log "Warning: CLI smoke check failed under PYTHONPATH=/app: $_cli_smoke_out"
    log "Warning: verify '$VENV/bin/grape --version' after install; an inherited PYTHONPATH must not shadow the venv (see #2790)"
  fi
fi

if [ -x "$VENV/bin/grape" ]; then
  _grape_version="$("$VENV/bin/grape" --version 2>/dev/null | head -1 || true)"
  _grape_commits_help="$("$VENV/bin/grape" git-repo commits --help 2>&1 || true)"
  case "$_grape_commits_help" in
    *--sha*)
      log "grape CLI capability verified: git-repo commits --sha available (version: ${_grape_version:-unknown})" ;;
    *)
      log "Warning: grape CLI lacks 'git-repo commits --sha' (version: ${_grape_version:-unknown}); branch/SHA commit verification is unavailable on this worker. Upgrade grape-cli, or use the fallback in help/api/10-git-repos.md (pulls get / contents --ref + local git log)." ;;
  esac
else
  log "Warning: no 'grape' CLI installed in $VENV/bin; 'git-repo commits --sha' is unavailable on this worker (worker keeps running)."
fi

umask 077
_PRESERVED_KEYS=""
_MANAGED_KEYS_RE='^(RUNTIME_TOKEN|RUNTIME_SERVER_URL|RUNTIME_DEVICE_NAME|RUNTIME_MAX_CONCURRENT_TASKS|RUNTIME_POLL_INTERVAL|RUNTIME_HEARTBEAT_INTERVAL|CLOUD_WORKER_PROVIDER|CLOUD_WORKER_SERVER_URL|CLOUD_WORKER_TOKEN|CLOUD_WORKER_DEVICE_NAME|CLOUD_WORKER_POLL_INTERVAL|CLOUD_WORKER_HEARTBEAT_INTERVAL|CLOUD_WORKER_CREDENTIAL_ID|CLOUD_WORKER_CREDENTIAL_UID|GRAPESANDBOX_DISABLED_PLATFORMS|GRAPE_ALLOW_ROOT_ENGINE|GRAPE_WORKER_CONFIG_DIR|GRAPE_WORKER_SERVICE_UNIT_NAME|PUPPETEER_CACHE_DIR|PLAYWRIGHT_BROWSERS_PATH)='
if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ] && [ ! -f "$ENV_FILE" ]; then
  if [ "$ROOT_MODE" = "1" ]; then _OLD_ENV="/etc/grape/runtime.env"; else _OLD_ENV="$HOME/.grape/runtime.env"; fi
  if [ -f "$_OLD_ENV" ]; then
    _NOT_CARRIED=$(grep -vE "$_MANAGED_KEYS_RE" "$_OLD_ENV" 2>/dev/null | grep -vE '^[[:space:]]*(#|$)' | grep -oE '^[A-Za-z_][A-Za-z0-9_]*' | sort -u | tr '\n' ' ' || true)
    if [ -n "$_NOT_CARRIED" ]; then
      log "WARN: shared runtime.env ($_OLD_ENV) has non-managed keys NOT carried into the instance config: $_NOT_CARRIED-- copy them manually into $ENV_FILE if still needed (first switch does not migrate, per user ruling 2026-12-10)"
    fi
  fi
fi
_PREV_ALLOW_ROOT=""
if [ -f "$ENV_FILE" ]; then
  _PREV_ALLOW_ROOT="$(grep -m1 '^GRAPE_ALLOW_ROOT_ENGINE=' "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
fi
_PREV_DISABLED_PLATFORMS=""
if [ -f "$ENV_FILE" ]; then
  _PREV_DISABLED_PLATFORMS="$(grep -m1 '^GRAPESANDBOX_DISABLED_PLATFORMS=' "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
fi
if [ -f "$ENV_FILE" ]; then
    _PRESERVED_KEYS=$(grep -vE "$_MANAGED_KEYS_RE" "$ENV_FILE" 2>/dev/null | grep -vE '^[[:space:]]*(#|$)' || true)
fi
if [ "$CRED_TYPE" = "sandbox" ]; then
  cat > "$ENV_FILE" <<EOF
CLOUD_WORKER_PROVIDER=$PLATFORM
CLOUD_WORKER_SERVER_URL=$SERVER
CLOUD_WORKER_TOKEN=$TOKEN
CLOUD_WORKER_DEVICE_NAME=$DEVICE
CLOUD_WORKER_POLL_INTERVAL=3
CLOUD_WORKER_HEARTBEAT_INTERVAL=15
CLOUD_WORKER_CREDENTIAL_ID=$CRED_ID
CLOUD_WORKER_CREDENTIAL_UID=$CRED_UID
PUPPETEER_CACHE_DIR=$INSTALL_DIR/.native-cache/$CACHE_ARCH_TAG/puppeteer
PLAYWRIGHT_BROWSERS_PATH=$INSTALL_DIR/.native-cache/$CACHE_ARCH_TAG/playwright
EOF
  if [ "${SANDBOX_KEEP_DISABLED_PLATFORMS:-0}" != "1" ]; then
    printf 'GRAPESANDBOX_DISABLED_PLATFORMS=\n' >> "$ENV_FILE"
  fi
else
  cat > "$ENV_FILE" <<EOF
RUNTIME_TOKEN=$TOKEN
RUNTIME_SERVER_URL=$SERVER
RUNTIME_DEVICE_NAME=$DEVICE
RUNTIME_MAX_CONCURRENT_TASKS=20
RUNTIME_POLL_INTERVAL=3
RUNTIME_HEARTBEAT_INTERVAL=15
PUPPETEER_CACHE_DIR=$INSTALL_DIR/.native-cache/$CACHE_ARCH_TAG/puppeteer
PLAYWRIGHT_BROWSERS_PATH=$INSTALL_DIR/.native-cache/$CACHE_ARCH_TAG/playwright
EOF
fi
if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ]; then
  printf 'GRAPE_WORKER_CONFIG_DIR=%s\n' "$CFG_DIR_FACT" >> "$ENV_FILE"
fi
printf 'GRAPE_WORKER_SERVICE_UNIT_NAME=%s\n' "$SERVICE_NAME" >> "$ENV_FILE"
if [ "$ROOT_MODE" != "1" ] && [ -n "${_PREV_ALLOW_ROOT:-}" ]; then
  printf 'GRAPE_ALLOW_ROOT_ENGINE=%s\n' "$_PREV_ALLOW_ROOT" >> "$ENV_FILE"
fi
if [ -n "${_PREV_DISABLED_PLATFORMS:-}" ] && \
   { [ "$CRED_TYPE" != "sandbox" ] || [ "${SANDBOX_KEEP_DISABLED_PLATFORMS:-0}" = "1" ]; }; then
  printf 'GRAPESANDBOX_DISABLED_PLATFORMS=%s\n' "$_PREV_DISABLED_PLATFORMS" >> "$ENV_FILE"
fi
if ! grep -q '^# GRAPE_MODEL_CHECK_DISABLED=' "$ENV_FILE" 2>/dev/null; then
  printf '# GRAPE_MODEL_CHECK_DISABLED=1  # emergency: skip install-time model check (hermes engine only; skip is always logged explicitly)\n' >> "$ENV_FILE"
fi
if [ "$ROOT_MODE" = "1" ]; then
  if [ -n "$_PREV_ALLOW_ROOT" ]; then
    printf 'GRAPE_ALLOW_ROOT_ENGINE=%s\n' "$_PREV_ALLOW_ROOT" >> "$ENV_FILE"
  else
    printf 'GRAPE_ALLOW_ROOT_ENGINE=1\n' >> "$ENV_FILE"
  fi
fi
if [ -n "$_PRESERVED_KEYS" ]; then
  printf '%s\n' "$_PRESERVED_KEYS" >> "$ENV_FILE"
fi
_HERMES_API_KEYS=(
  HERMES_CUSTOM_API_DEEPSEEK_COM_API_KEY
  HERMES_CUSTOM_OPENGW_CLOUDDEVELOPER_CLUB_API_KEY
  OPENGW_API_KEY
)
for _key_name in "${_HERMES_API_KEYS[@]}"; do
  _key_value="${!_key_name:-}"
  if [ -n "$_key_value" ]; then
    if ! grep -q "^${_key_name}=" "$ENV_FILE" 2>/dev/null; then
      printf '%s=%s\n' "$_key_name" "$_key_value" >> "$ENV_FILE"
    fi
  fi
done
unset _key_name _key_value
chmod 600 "$ENV_FILE" 2>/dev/null || true
log "Runtime config written to $ENV_FILE (token + controller address)"

_bwrap_ok() {
  command -v bwrap >/dev/null 2>&1 && bwrap --ro-bind / / --proc /proc --dev /dev sh -c 'exit 0' 2>/dev/null
}
install_bwrap() {
  if _bwrap_ok; then
    log "bwrap already usable (agent filesystem isolation lock ready)"
    return 0
  fi
  if [ "$ROOT_MODE" = "1" ]; then
    log "Installing bwrap (bubblewrap) + relaxing AppArmor restriction (setuid)..."
    if command -v apt-get >/dev/null 2>&1; then
      apt-get update -qq >/dev/null 2>&1 || true
      apt-get install -y -qq bubblewrap >/dev/null 2>&1 || log "Warning: apt bwrap install failed"
      if command -v bwrap >/dev/null 2>&1; then
        chmod u+s /usr/bin/bwrap || log "Warning: failed to set bwrap setuid bit"
        dpkg-statoverride --add root root 4755 /usr/bin/bwrap >/dev/null 2>&1 || true
      fi
    elif command -v yum >/dev/null 2>&1; then
      yum install -y -q bubblewrap >/dev/null 2>&1 || log "Warning: yum bwrap install failed"
      command -v bwrap >/dev/null 2>&1 && chmod u+s /usr/bin/bwrap
    else
      log "Warning: neither apt nor yum found, cannot auto-install bwrap"
    fi
    if _bwrap_ok; then
      log "bwrap installed (agent filesystem isolation lock ready)"
    else
      log "Warning: bwrap still unusable (AppArmor strict) -- filesystem lock downgraded OFF (worker runs normally)"
    fi
  else
    log "Hint: no usable bwrap detected (needed by agent filesystem isolation). To enable, re-run this script as root (add --root), or manually run:"
    log "  sudo apt-get install -y bubblewrap && sudo dpkg-statoverride --add root root 4755 /usr/bin/bwrap"
    log "  (without bwrap the worker still runs, only the filesystem isolation lock is off)"
  fi
}
if [ "$CRED_TYPE" = "sandbox" ]; then
  log "Sandbox worker mode: skipping bwrap (engines live in remote cloud sandboxes, no local isolation needed)"
else
  install_bwrap
fi

if [ "$ROOT_MODE" = "1" ]; then
  if ! command -v sshpass >/dev/null 2>&1; then
    apt-get install -y -qq sshpass 2>/dev/null || yum install -y -q sshpass 2>/dev/null || true
    log "sshpass installed (SRE remote deploy password auth)"
  fi
fi


provision_codearts_trust() {
  command -v codearts >/dev/null 2>&1 || return 0
  _oc_data="$HOME/.codeartsdoer/cli-data"
  mkdir -p "$_oc_data"
  _oc_tasks="${CODEARTS_TASKS_DIR:-/var/cache/codearts-tasks}"
  if [ -x "$VENV/bin/python" ]; then
    "$VENV/bin/python" -c "
import sys
sys.path.insert(0, '$INSTALL_DIR')
try:
    from src.domains.runtime.engine.codearts import write_trust_settings
except ImportError:  # M0 之前的包，函数仍在 agents 命名空间
    from src.domains.runtime.agents.codearts import write_trust_settings
write_trust_settings('$_oc_data', ['$INSTALL_DIR', '$_oc_tasks'])
" && log "codearts folder trust configured (write_trust_settings: trustedFolders += $INSTALL_DIR)" && return 0
  fi
  python3 - "$_oc_data/settings.json" "$INSTALL_DIR" "$_oc_tasks" <<'PYEOF' || log "Warning: codearts trust config write failed (does not affect worker registration)"
import json, os, sys
path, dirs = sys.argv[1], sys.argv[2:]
settings = {}
try:
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            settings = loaded
except Exception:
    settings = {}
sec = settings.get("security") if isinstance(settings.get("security"), dict) else {}
ft = sec.get("folderTrust") if isinstance(sec.get("folderTrust"), dict) else {}
if "enabled" not in ft:
    ft["enabled"] = True
folders = sec.get("trustedFolders") if isinstance(sec.get("trustedFolders"), list) else []
for d in dirs:
    if d and d not in folders:
        folders.append(d)
sec["folderTrust"], sec["trustedFolders"] = ft, folders
settings["security"] = sec
with open(path, "w", encoding="utf-8") as f:
    json.dump(settings, f, indent=2)
PYEOF
  log "codearts folder trust configured (trustedFolders += $INSTALL_DIR)"
}
provision_codearts_trust

if [ -f "$INSTALL_DIR/scripts/codearts_cli_data_provision.sh" ]; then
  . "$INSTALL_DIR/scripts/codearts_cli_data_provision.sh"
  provision_codearts_cli_data_default || \
    log "Warning: codearts KERNEL_DATA_DIR provisioning reported failure (does not affect worker registration)"
else
  log "Warning: scripts/codearts_cli_data_provision.sh missing from package (skip codearts KERNEL_DATA_DIR provisioning)"
fi

install_codegraph() {
  if command -v codegraph >/dev/null 2>&1; then
    log "codegraph already present ($(codegraph --version 2>/dev/null || echo unknown)), skipping"
    return 0
  fi
  if command -v npm >/dev/null 2>&1; then
    log "Installing codegraph (npm install -g @colbymchenry/codegraph)..."
    if timeout 300 npm install -g @colbymchenry/codegraph >/dev/null 2>&1 && command -v codegraph >/dev/null 2>&1; then
      log "codegraph installed ($(codegraph --version 2>/dev/null || echo unknown))"
      return 0
    fi
    log "Warning: codegraph npm install failed"
  fi
  if [ -f "$INSTALL_DIR/scripts/install-codegraph.sh" ]; then
    log "Trying bundled offline installer scripts/install-codegraph.sh..."
    bash "$INSTALL_DIR/scripts/install-codegraph.sh" --src "$INSTALL_DIR/scripts" && command -v codegraph >/dev/null 2>&1 && \
      log "codegraph installed offline" && return 0
    log "Warning: offline codegraph install unavailable (no matching platform tgz bundled)"
  fi
  log "Warning: codegraph NOT installed -- project-info full generation degraded with explicit warning."
  log "  Hint: install Node.js then npm install -g @colbymchenry/codegraph, or place platform tgz in scripts/ and re-run"
  return 0
}
install_codegraph

if command -v codegraph >/dev/null 2>&1; then
  log "codegraph check OK: $(codegraph --version 2>/dev/null || echo 'present')"
else
  log "Warning: codegraph check FAILED ('codegraph --version' not available); worker runs fine, knowledge baseline will be degraded"
fi


start_background_detached() {
  local _script="${1:?}" _log="${2:?}"
  local _pidfile="$INSTALL_DIR/data/worker.pid"
  local _self_sid _pid _sid _i
  _self_sid="$(ps -o sid= -p $$ 2>/dev/null | tr -d ' ' || true)"
  rm -f "$_pidfile" 2>/dev/null || true
  local _setsid_fork=""
  if command -v setsid >/dev/null 2>&1; then
    if setsid --fork true >/dev/null 2>&1; then _setsid_fork=1; fi
  fi
  if [ -n "$_setsid_fork" ]; then
    ( setsid --fork bash "$_script" >> "$_log" 2>&1 < /dev/null & )
  elif command -v setsid >/dev/null 2>&1; then
    ( setsid bash "$_script" >> "$_log" 2>&1 < /dev/null & )
  else
    log "Warning: setsid not found; falling back to nohup (process may not survive shell exit in containers)"
    ( nohup bash "$_script" >> "$_log" 2>&1 < /dev/null & )
  fi
  disown 2>/dev/null || true
  for _i in $(seq 1 20); do
    [ -s "$_pidfile" ] && break
    sleep 0.5
  done
  _pid="$(tr -d '[:space:]' < "$_pidfile" 2>/dev/null || true)"
  if [ -z "$_pid" ] || ! kill -0 "$_pid" 2>/dev/null; then
    return 1
  fi
  _sid="$(ps -o sid= -p "$_pid" 2>/dev/null | tr -d ' ' || true)"
  if [ -n "$_self_sid" ] && [ "$_sid" = "$_self_sid" ]; then
    log "Warning: worker pid $_pid is still in the installer session (sid=$_sid); it may die when this shell exits"
    log "         Manual fix: setsid bash $START_SCRIPT > $INSTALL_DIR/data/daemon.log 2>&1 &"
    printf '%s\n' "$_pid"
    return 2
  fi
  printf '%s\n' "$_pid"
  return 0
}

MODEL_GATE_STATE_FILE="$CFG_DIR/model_gate_failures"
MODEL_GATE_ALERT_THRESHOLD=3

read_env_flag() {
  _ref_key="$1"
  _ref_file="$2"
  [ -f "$_ref_file" ] || return 0
  sed -n -e "s/^[[:space:]]*export[[:space:]][[:space:]]*${_ref_key}=//p" \
         -e "s/^[[:space:]]*${_ref_key}=//p" "$_ref_file" 2>/dev/null \
    | tail -1 \
    | sed -e 's/#.*$//' \
    | tr -d "\"' \t\r" || true
}

hermes_model_gate() {
  _hg_home="${HERMES_HOME:-$HOME/.hermes}"
  _hg_state="${MODEL_GATE_STATE_FILE:-$CFG_DIR/model_gate_failures}"
  _hg_threshold="${MODEL_GATE_ALERT_THRESHOLD:-3}"
  if [ ! -f "$_hg_home/config.yaml" ]; then
    log "No hermes config found ($_hg_home/config.yaml), skipping model validation"
    rm -f "$_hg_state" 2>/dev/null || true
    return 0
  fi
  log "Validating hermes model config against gateway /v1/models ($_hg_home/config.yaml, Issue #2545)..."
  log "  Scope: this check only affects the hermes engine -- other engines on this machine and this worker's code upgrade are NOT affected (Issue #4526)"
  _hg_out="$(mktemp)"
  _hg_rc=0
  ( cd "$INSTALL_DIR" && "$VENV/bin/python" -m src.domains.runtime.engine.engine_model --check --hermes-home "$_hg_home" ) >"$_hg_out" 2>&1 || _hg_rc=$?
  while IFS= read -r _hg_line; do log "  $_hg_line"; done < "$_hg_out"
  if [ "$_hg_rc" -eq 0 ]; then
    if grep -qF "模型检查已跳过（人工指定）" "$_hg_out" 2>/dev/null; then
      log "hermes model config validation SKIPPED by GRAPE_MODEL_CHECK_DISABLED (explicit escape hatch, Issue #4526)"
      printf '0\tskipped\tGRAPE_MODEL_CHECK_DISABLED\n' > "$_hg_state" 2>/dev/null || true
    elif grep -qi 'unreachable\|response unusable\|nothing to validate' "$_hg_out" 2>/dev/null; then
      log "hermes model config validation DEGRADED (gateway unreachable/unusable) -- install continues; re-run the self-check when the network is back"
      printf '0\tunreachable\tgateway-unreachable\n' > "$_hg_state" 2>/dev/null || true
    else
      log "hermes model config validation passed (models aligned with gateway /v1/models)"
      rm -f "$_hg_state" 2>/dev/null || true
    fi
  else
    _hg_reason="$(grep -m1 'missing from gateway:' "$_hg_out" 2>/dev/null | sed -e 's/.*missing from gateway:[[:space:]]*//' -e 's/[[:space:]]*$//' | cut -c1-120 || true)"
    [ -n "$_hg_reason" ] || _hg_reason="unknown"
    _hg_streak=0
    _hg_prev=""
    if [ -f "$_hg_state" ]; then
      IFS=$'\t' read -r _hg_streak _hg_prev _hg_tail < "$_hg_state" 2>/dev/null || true
    fi
    case "$_hg_streak" in ''|*[!0-9]*) _hg_streak=0 ;; esac
    if [ "$_hg_streak" -gt 0 ] && [ "$_hg_prev" = "$_hg_reason" ]; then
      _hg_streak=$((_hg_streak + 1))
    else
      _hg_streak=1
    fi
    printf '%s\t%s\t%s\n' "$_hg_streak" "$_hg_reason" "misaligned" > "$_hg_state" 2>/dev/null || true
    log "Warning: hermes model config validation FAILED: configured model name(s) not in the gateway /v1/models list (non-blocking, install continues; hermes engine only; emergency bypass: GRAPE_MODEL_CHECK_DISABLED=1; see $INSTALL_DIR/docs/deployment/model-gateway-alignment.md)"
    if [ "$_hg_streak" -ge "$_hg_threshold" ]; then
      log "[model-gate] ALERT: hermes model misalignment repeated $_hg_streak consecutive installs (missing: $_hg_reason) -- this round is bypassed by design (Issue #4526 B tier); platform records model_alignment=misaligned (Engines view). Fix config.yaml: model.default / model_aliases / custom_providers."
    fi
  fi
  rm -f "$_hg_out" 2>/dev/null || true
  return 0
}

if [ -z "${GRAPE_MODEL_CHECK_DISABLED:-}" ] && [ -f "$ENV_FILE" ]; then
  _hg_disabled="$(read_env_flag GRAPE_MODEL_CHECK_DISABLED "$ENV_FILE")"
  if [ -n "$_hg_disabled" ]; then
    export GRAPE_MODEL_CHECK_DISABLED="$_hg_disabled"
    log "Model check escape hatch picked up from $ENV_FILE (GRAPE_MODEL_CHECK_DISABLED=$_hg_disabled)"
  fi
  unset _hg_disabled
fi
hermes_model_gate || log "Warning: model gate internal error (ignored, install continues; see Issue #4526)"

registry_guard

_BOOT_STAMP="$(date '+%Y-%m-%d %H:%M:%S')"
_LOG_OFFSET=$( { wc -c < "$INSTALL_DIR/data/worker.log"; } 2>/dev/null || true )
_LOG_OFFSET="${_LOG_OFFSET// /}"
_LOG_OFFSET="${_LOG_OFFSET:-0}"
_USING_SYSTEMD=""

_worker_log_has() {
  local _needle="$1"
  if [ -n "${_USING_SYSTEMD:-}" ]; then
    if journalctl -u runtime-agent --since "$_BOOT_STAMP" --no-pager 2>/dev/null \
        | grep -q -- "$_needle"; then
      return 0
    fi
  fi
  if [ -f "$INSTALL_DIR/data/worker.log" ]; then
    if tail -c "+$((_LOG_OFFSET + 1))" "$INSTALL_DIR/data/worker.log" 2>/dev/null \
        | grep -q -- "$_needle"; then
      return 0
    fi
  fi
  return 1
}

if [ "$ROOT_MODE" = "1" ] && _has_systemd; then
  _USING_SYSTEMD=1
  if [ -f "$SERVICE_FILE" ] && ! grep -qxF "WorkingDirectory=$INSTALL_DIR" "$SERVICE_FILE" 2>/dev/null; then
    log "!!! $SERVICE_FILE already exists and belongs to another install dir: $(grep -F 'WorkingDirectory=' "$SERVICE_FILE" 2>/dev/null | head -1)"
    fail "systemd unit $SERVICE_NAME is owned by another worker instance; pass --service-name <unique-name> or use a separate --dir"
  fi
  _RESTART_POLICY="always"
  _START_LIMIT_BURST="0"
  if [ "$CRED_TYPE" = "sandbox" ]; then
    _RESTART_POLICY="on-failure"
    _START_LIMIT_BURST="5"
  fi
  _UNIT_FACT_ENV=""
  if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ]; then
    _UNIT_FACT_ENV="Environment=GRAPE_WORKER_CONFIG_DIR=$CFG_DIR_FACT"
  fi
  cat > "$SERVICE_FILE" <<EOF
[Unit]
Description=Grape RuntimeAgent (edge, $DEVICE)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=$_START_LIMIT_BURST

[Service]
Type=simple
User=root
WorkingDirectory=$INSTALL_DIR
ExecStart=$VENV/bin/python -m ${WORKER_MODULE}
Restart=$_RESTART_POLICY
RestartSec=5
LimitNOFILE=524288
Environment=PYTHONUNBUFFERED=1
Environment=PATH=$INSTALL_DIR/.venv/bin:$HOME/.local/bin:$HOME/.local/npm-global/bin:$HOME/.local/share/pnpm:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
UnsetEnvironment=PYTHONHOME PYTHONPATH
EnvironmentFile=$ENV_FILE
${_UNIT_FACT_ENV}

[Install]
WantedBy=multi-user.target
EOF
  _DROPIN_DIR="/etc/systemd/system/${SERVICE_NAME}.service.d"
  mkdir -p "$_DROPIN_DIR"
  cat > "$_DROPIN_DIR/limit-nofile.conf" <<EOF
[Service]
LimitNOFILE=524288
EOF
  cat > "$_DROPIN_DIR/30-allow-root.conf" <<EOF
[Service]
Environment=GRAPE_ALLOW_ROOT_ENGINE=1
EOF
  systemctl daemon-reload
  systemctl enable $SERVICE_NAME >/dev/null 2>&1 || true
  systemctl reset-failed $SERVICE_NAME >/dev/null 2>&1 || true
  _log_start_sd="$(log_line_watermark "$INSTALL_DIR/data/worker.log")"
  systemctl restart $SERVICE_NAME || { restore_upgrade_backup systemd start_failed || true; fail "New agent failed to start (rollback attempted); check journalctl -u $SERVICE_NAME"; }
  _reg_t0="$(date +%s)"
  sleep 3
  _unit_state="$(systemctl show $SERVICE_NAME --property=ActiveState --value 2>/dev/null || true)"
  _unit_sub="$(systemctl show $SERVICE_NAME --property=SubState --value 2>/dev/null || true)"
  if [ "$_unit_state" != "active" ] || [ "$_unit_sub" = "auto-restart" ] \
     || journalctl -u $SERVICE_NAME --since "-10 seconds" --no-pager 2>/dev/null | grep -q "Traceback"; then
    restore_upgrade_backup systemd start_failed || true
    fail "New agent crashed on startup (active=$_unit_state sub=$_unit_sub, rollback attempted); logs: journalctl -u $SERVICE_NAME"
  fi
  _reg_ok=""
  _reg_early_fail=""
  _reg_miss=0
  _reg_wait_seconds="$(reg_wait_seconds)"
  _reg_timeout_loops="$((_reg_wait_seconds / 3))"
  _own_cmd_pat="$(regex_escape_path "$VENV/bin/python").*-m ${WORKER_MODULE_PAT}"
  for _i in $(seq 1 $_reg_timeout_loops); do
    _start_ts="$(systemctl show $SERVICE_NAME --property=ExecMainStartTimestamp --value 2>/dev/null || true)"
    if [ -n "$_start_ts" ]; then
      _since_ts="$(date -d "$_start_ts -2 seconds" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || true)"
      if [ -n "$_since_ts" ] \
         && journalctl -u $SERVICE_NAME --since "$_since_ts" --no-pager 2>/dev/null | grep -q "$REGISTER_LOG"; then
        _reg_ok=1; break
      fi
    fi
    if journalctl -u $SERVICE_NAME --since "-15 min" --no-pager 2>/dev/null | grep -q "$REGISTER_LOG"; then
      if pgrep -f "$_own_cmd_pat" >/dev/null 2>&1; then
        _reg_ok=1; break
      fi
    fi
    if [ -f "$INSTALL_DIR/data/worker.log" ] \
       && tail -n "+$((_log_start_sd + 1))" "$INSTALL_DIR/data/worker.log" 2>/dev/null | grep -q "$REGISTER_LOG"; then
      _reg_ok=1; break
    fi
    if [ -n "${_since_ts:-}" ] \
       && journalctl -u $SERVICE_NAME --since "$_since_ts" --no-pager 2>/dev/null | grep -qE "Traceback \(most recent call last\)|CRITICAL: Worker crashed"; then
      _reg_early_fail="start_failed"; break
    fi
    if pgrep -f "$_own_cmd_pat" >/dev/null 2>&1; then
      _reg_miss=0
    else
      _reg_miss=$((_reg_miss + 1))
      _unit_state_now="$(systemctl show $SERVICE_NAME --property=ActiveState --value 2>/dev/null || true)"
      _unit_sub_now="$(systemctl show $SERVICE_NAME --property=SubState --value 2>/dev/null || true)"
      if [ "$_unit_sub_now" = "auto-restart" ] || [ "$_unit_state_now" = "failed" ] || [ "$_reg_miss" -ge 3 ]; then
        _reg_early_fail="process_failed"; break
      fi
    fi
    sleep 3
  done
  if [ -n "$_reg_ok" ]; then
    _main_pid="$(systemctl show "$SERVICE_NAME" --property=MainPID --value 2>/dev/null || true)"
    registry_register "${_main_pid:-}"
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    log "Started via systemd and registered ($SERVICE_NAME, pid ${_main_pid:-unknown}, elapsed ${_reg_elapsed}s, window ${_reg_wait_seconds}s)"
  elif [ -n "$_reg_early_fail" ]; then
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    if restore_upgrade_backup systemd "$_reg_early_fail"; then
      log "New agent $(rollback_reason_label "$_reg_early_fail") after ${_reg_elapsed}s (window ${_reg_wait_seconds}s) -- rolled back to old version"
    else
      log "New agent $(rollback_reason_label "$_reg_early_fail") after ${_reg_elapsed}s and rollback failed, worker state abnormal; manual check: journalctl -u $SERVICE_NAME"
    fi
  else
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    _ev_since=""
    if [ -n "${_start_ts:-}" ]; then
      _ev_since="$(date -d "${_start_ts} -2 seconds" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || true)"
    fi
    _ev_j_anchored=0
    if [ -n "$_ev_since" ]; then
      _ev_j_anchored="$(journalctl -u $SERVICE_NAME --since "$_ev_since" --no-pager 2>/dev/null | grep -c "$REGISTER_LOG" || true)"
    fi
    _ev_j_wide="$(journalctl -u $SERVICE_NAME --since "-15 min" --no-pager 2>/dev/null | grep -c "$REGISTER_LOG" || true)"
    _ev_pids="$(pgrep -f "$_own_cmd_pat" 2>/dev/null | tr '\n' ' ' || true)"
    _ev_pids="${_ev_pids% }"
    if [ -f "$INSTALL_DIR/data/worker.log" ]; then
      _ev_log_hits="$(tail -n "+$((_log_start_sd + 1))" "$INSTALL_DIR/data/worker.log" 2>/dev/null | grep -c "$REGISTER_LOG" || true)"
      _ev_log="present (watermark=$_log_start_sd, new registered lines=$_ev_log_hits)"
    else
      _ev_log="absent (systemd unit writes to journal, not worker.log)"
    fi
    log_registration_evidence "New agent registration timed out after ${_reg_wait_seconds}s (${_reg_timeout_loops} polls, elapsed ${_reg_elapsed}s); three-check evidence before rollback:"
    log_registration_evidence "  journal anchored: start_ts='${_start_ts:-<empty>}' since='${_ev_since:-<unparsed, anchored check skipped>}' hits=$_ev_j_anchored"
    log_registration_evidence "  journal wide(-15 min): hits=$_ev_j_wide marker='$REGISTER_LOG'"
    log_registration_evidence "  pgrep: pattern='$_own_cmd_pat' pids='${_ev_pids:-<none>}'"
    log_registration_evidence "  worker.log: $_ev_log"
    if restore_upgrade_backup systemd registration_timeout; then
      log "New agent registration timed out after ${_reg_wait_seconds}s (elapsed ${_reg_elapsed}s) -- rolled back to old version (new version may not reach the master)"
    else
      log "New agent registration timed out after ${_reg_wait_seconds}s and rollback failed, worker state abnormal; manual check: journalctl -u $SERVICE_NAME"
    fi
  fi
else
  if [ "$ROOT_MODE" = "1" ] && ! _has_systemd; then
    log "Root mode but systemd unavailable (container?), falling back to nohup/setsid"
    START_SCRIPT="$INSTALL_DIR/start-worker.sh"
  fi
  _FACT_EXPORT_LINE=""
  if [ "$CFG_DIR" = "$INSTALL_DIR/etc" ]; then
    _FACT_EXPORT_LINE="export GRAPE_WORKER_CONFIG_DIR=\"$CFG_DIR_FACT\""
  fi
  cat > "$START_SCRIPT" <<EOF

SCRIPT_DIR="\$(cd "\$(dirname "\$0")" && pwd)"
MAX_RESTARTS=10
RESTART_WINDOW=3600
RESTART_DELAY=5

if [ "\$1" != "--no-daemon" ]; then
  echo \$\$ > "$INSTALL_DIR/data/worker.pid"
  RESTART_COUNT=0
  WINDOW_START=\$(date +%s)
  while true; do
    echo "[\$(date '+%Y-%m-%d %H:%M:%S')] Starting worker (attempt \$((RESTART_COUNT + 1)))..."
    "\$0" --no-daemon &
    WORKER_PID=\$!
    echo \$WORKER_PID > "$INSTALL_DIR/data/worker.agent.pid"
    wait \$WORKER_PID
    EXIT_CODE=\$?
    NOW=\$(date +%s)
    ELAPSED=\$((NOW - WINDOW_START))
    if [ \$ELAPSED -gt \$RESTART_WINDOW ]; then
      RESTART_COUNT=0
      WINDOW_START=\$NOW
    fi
    RESTART_COUNT=\$((RESTART_COUNT + 1))
    if [ \$RESTART_COUNT -ge \$MAX_RESTARTS ]; then
      echo "[\$(date '+%Y-%m-%d %H:%M:%S')] CRITICAL: Worker crashed \$RESTART_COUNT times, stopping daemon."
      exit 1
    fi
    echo "[\$(date '+%Y-%m-%d %H:%M:%S')] Worker exited (code=\$EXIT_CODE), restarting in \${RESTART_DELAY}s... (\$RESTART_COUNT/\$MAX_RESTARTS)"
    sleep \$RESTART_DELAY
  done
  exit 0
fi

cd "$INSTALL_DIR"
unset PYTHONPATH
unset PYTHONHOME
export PATH="$INSTALL_DIR/.venv/bin:\$HOME/.opencode/bin:\$HOME/.local/bin:\$HOME/.local/npm-global/bin:\$HOME/.local/share/pnpm:\$PATH"
if [ "\$(id -u)" = "0" ]; then export GRAPE_ALLOW_ROOT_ENGINE=1; fi
${_FACT_EXPORT_LINE}
set -a; . "$ENV_FILE"; set +a
if [ -f "$INSTALL_DIR/scripts/codearts_cli_data_provision.sh" ]; then
  . "$INSTALL_DIR/scripts/codearts_cli_data_provision.sh"
  provision_codearts_cli_data_default || echo "[start-worker] warning: codearts KERNEL_DATA_DIR provisioning failed (worker still starts)"
fi
exec "$VENV/bin/python" -m ${WORKER_MODULE}
EOF
  chmod +x "$START_SCRIPT"

  _pat="$(regex_escape_path "$VENV/bin/python")"
  _pids_before="$(pgrep -f "${_pat}.*-m ${WORKER_MODULE_PAT}" 2>/dev/null | tr '\n' ' ' || true)"
  _pids_before=" $_pids_before"
  stop_own_worker
  _log_start="$(log_line_watermark "$INSTALL_DIR/data/worker.log")"
  _detach_rc=0
  _detach_pid="$(start_background_detached "$START_SCRIPT" "$INSTALL_DIR/data/worker.log")" || _detach_rc=$?
  if [ "$_detach_rc" = "1" ]; then
    log "Warning: background start could not confirm a live daemon (see $INSTALL_DIR/data/worker.log)"
    log "         Manual fix: setsid bash $START_SCRIPT > $INSTALL_DIR/data/daemon.log 2>&1 &"
  elif [ "$_detach_rc" = "2" ]; then
    log "Warning: daemon $_detach_pid did not detach from this shell session (container?)"
  else
    log "Worker daemon started detached (pid ${_detach_pid:-unknown})"
  fi
  if ! _alive="$(wait_new_agent_alive "$_pids_before" "$_pat" "$WORKER_MODULE_PAT")"; then
    restore_upgrade_backup nohup start_failed || true
    fail "New agent failed to start (rollback attempted); logs: $INSTALL_DIR/data/worker.log"
  fi
  _reg_t0="$(date +%s)"
  _reg_wait_seconds="$(reg_wait_seconds)"
  _reg_timeout_loops="$((_reg_wait_seconds / 3))"
  _reg_wait_rc=0
  wait_runtime_registered "$INSTALL_DIR/data/worker.log" "$((_log_start + 1))" "$REGISTER_LOG" "$_reg_timeout_loops" "$_alive" || _reg_wait_rc=$?
  if [ "$_reg_wait_rc" = "0" ]; then
    registry_register "$_alive"
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    log "Started in background and registered (pid $_alive, unit $SERVICE_NAME, elapsed ${_reg_elapsed}s, window ${_reg_wait_seconds}s), log: $INSTALL_DIR/data/worker.log"
    _dp="$(tr -d '[:space:]' < "$INSTALL_DIR/data/worker.pid" 2>/dev/null || true)"
    if [ -n "$_dp" ] && ! kill -0 "$_dp" 2>/dev/null; then
      log "Warning: daemon $_dp is gone right after registration (container killed it?)"
      log "         Last lines of $INSTALL_DIR/data/worker.log:"
      tail -n 5 "$INSTALL_DIR/data/worker.log" 2>/dev/null | sed 's/^/           /' || true
      log "         Manual fix: setsid bash $START_SCRIPT > $INSTALL_DIR/data/daemon.log 2>&1 &"
    fi
  elif [ "$_reg_wait_rc" = "1" ]; then
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    if restore_upgrade_backup nohup registration_timeout; then
      log "New agent process alive but not registered after ${_reg_wait_seconds}s (elapsed ${_reg_elapsed}s) -- rolled back (new version may not reach the master, e.g. a 502 window upgrade)"
    else
      log "New agent registration timed out after ${_reg_wait_seconds}s and rollback failed, worker state abnormal; manual check: $INSTALL_DIR/data/worker.log"
    fi
  else
    _reg_reason="start_failed"
    if [ "$_reg_wait_rc" = "2" ]; then
      _reg_reason="process_failed"
    fi
    _reg_elapsed="$(reg_elapsed_seconds "$_reg_t0")"
    if restore_upgrade_backup nohup "$_reg_reason"; then
      log "New agent $(rollback_reason_label "$_reg_reason") (rc=${_reg_wait_rc}) after ${_reg_elapsed}s (window ${_reg_wait_seconds}s) -- rolled back to old version"
    else
      log "New agent $(rollback_reason_label "$_reg_reason") (rc=${_reg_wait_rc}) after ${_reg_elapsed}s and rollback failed, worker state abnormal; manual check: $INSTALL_DIR/data/worker.log"
    fi
  fi
fi

if [ "$CRED_TYPE" = "sandbox" ]; then
  log "Sandbox worker install complete! Verify:"
  log "  Check log: $INSTALL_DIR/data/worker.log  -> should show cloud_worker registered + engine list"
  log "  Controller WebUI: runtimes page should show device $DEVICE; sandbox page should list this platform s sandboxes/templates"
  log "Service installed: $SERVICE_NAME (systemctl status/restart/stop it)"
  log "  state dir: $CFG_DIR"
else
  log "Install complete! Verify registration:"
  log "  Check log: $INSTALL_DIR/data/worker.log  -> should show RuntimeAgent registered (with no engines it is 'registered: []', which is normal)"
  log "  Controller WebUI Workers page should show device $DEVICE"
fi
