#!/usr/bin/env bash
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
LOGS="${GRAPE_AGENT_LOG_DIR:-/home/grape/grape-logs}"
PY="$REPO/venv/bin/python"
DRY=0
ONLY_USER=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --owner-user) shift; ONLY_USER="${1:-}" ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
  shift
done
[ -x "$PY" ] || { echo "FATAL: $PY 不存在（部署目录 venv 未建好）" >&2; exit 1; }
mkdir -p "$LOGS"

mapfile -t PIDS < <(pgrep -f "python.*-m src.domains.runtime.engine.agent" 2>/dev/null || true)
if [ "${#PIDS[@]}" -eq 0 ]; then
  echo "[agent-upgrade] 未发现运行中的 agent 进程"
else
  echo "[agent-upgrade] 发现 ${#PIDS[@]} 个 agent 进程"
fi

STOPPED=0
for pid in "${PIDS[@]}"; do
  [ -r "/proc/$pid/cmdline" ] || continue
  _user="$(stat -c %U "/proc/$pid" 2>/dev/null || echo '')"
  if [ -n "$ONLY_USER" ] && [ "$_user" != "$ONLY_USER" ]; then
    echo "  pid=$pid user=$_user 跳过（--owner-user=$ONLY_USER）"
    continue
  fi
  _argv0="$(tr '\0' '\n' < "/proc/$pid/cmdline" 2>/dev/null | head -1)"
  _repo="$(dirname "$(dirname "$_argv0")")"
  if [ "$_repo" = "$REPO" ]; then
    echo "  pid=$pid user=$_user 已在部署目录（$_repo），跳过"
    continue
  fi
  _home="$(tr '\0' '\n' < "/proc/$pid/environ" 2>/dev/null | sed -n 's/^HOME=//p' | head -1)"
  _env_file="/tmp/agent-env-$pid.env"
  if [ "$DRY" -eq 0 ]; then
    umask 077
    tr '\0' '\n' < "/proc/$pid/environ" 2>/dev/null \
      | grep -E '^RUNTIME_[A-Z_]+=' > "$_env_file" || true
    chmod 600 "$_env_file"
  fi
  echo "  pid=$pid user=$_user 旧代码目录=$_repo → 切到 $REPO"
  if [ "$DRY" -eq 0 ]; then
    kill "$pid" 2>/dev/null
    for _ in 1 2 3 4 5; do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
    kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null
    _home_dir="${_home:-/home/grape}"
    _PATH="$REPO/venv/bin:$_home_dir/.local/bin:$_home_dir/.local/npm-global/bin:$_home_dir/.local/share/pnpm:$_home_dir/.opencode/bin:/usr/local/bin:/usr/bin:/bin"
    chown "$_user": "$_env_file" 2>/dev/null || true
    chmod 600 "$_env_file" 2>/dev/null || true
    nohup runuser -u "$_user" -- bash -c \
      "set -a; . '$_env_file'; set +a; export HOME='$_home_dir'; export PATH='$_PATH'; cd '$REPO'; exec '$PY' -m src.domains.runtime.engine.agent" \
      >> "$LOGS/agent.log" 2>&1 &
    echo $! > "/tmp/agent-new-$pid.pid"
    sleep 1
    _new="$(cat "/tmp/agent-new-$pid.pid" 2>/dev/null || echo '')"
    if [ -n "$_new" ] && kill -0 "$_new" 2>/dev/null; then
      echo "    新进程 pid=$_new 已启动（日志 $LOGS/agent.log）"
      STOPPED=$((STOPPED+1))
    else
      echo "    WARN: 新进程未存活，检查 $LOGS/agent.log" >&2
    fi
    rm -f "$_env_file"
  else
    STOPPED=$((STOPPED+1))
  fi
done

echo "[agent-upgrade] 切换 $STOPPED 个进程"

for _home in $(awk -F: '$3>=1000 && $7 !~ /nologin|false/ {print $6}' /etc/passwd); do
  _co="$_home/grape-new-version2"
  [ -d "$_co" ] || continue
  if [ "$DRY" -eq 0 ]; then
    mkdir -p "$_co/.grape"
    rsync -a --delete "$REPO/.grape/skills/" "$_co/.grape/skills/" 2>/dev/null \
      || cp -a "$REPO/.grape/skills/." "$_co/.grape/skills/"
    chown -R "$(stat -c %U "$_home"):$(stat -c %G "$_home")" "$_co/.grape" 2>/dev/null
    echo "  skills -> $_co/.grape/skills ($(find "$_co/.grape/skills" -type f 2>/dev/null | wc -l) files)"
  else
    echo "  [dry-run] 将补齐 skills -> $_co/.grape/skills"
  fi
done
for pid in $(pgrep -f "python.*-m src.domains.runtime.engine.agent" 2>/dev/null || true); do
  _argv0="$(tr '\0' '\n' < "/proc/$pid/cmdline" 2>/dev/null | head -1)"
  _user="$(stat -c %U "/proc/$pid" 2>/dev/null || echo '')"
  echo "  running pid=$pid user=$_user interpreter=$_argv0"
done