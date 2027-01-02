#!/usr/bin/env bash
# Issue #3847：原生部署的网关公共片段「幂等下发 + nginx -t 守卫 + 失败回滚」。
#
# 背景（PR #1998 R3 复审 Optional）：Issue #3847 的加固依赖 3 个公共片段，原先只能手工
# `cp` 到 /etc/nginx/conf.d 并手工改主 nginx.conf（main 上下文）。漏拷/漏 include 会让
# 网关启动即 [emerg]，或失去 worker_shutdown_timeout 的优雅退出。本脚本按
# deploy/install-nginx-gzip.sh 的模式做成一次下发：拷贝 → nginx -t → 失败回滚 → reload。
#
# 下发内容：
#   1. nginx-grape-upstream.inc            → $NGINX_CONF_DIR/（重试 + 客户端 keepalive）
#   2. nginx-grape-upstream-keepalive.inc  → $NGINX_CONF_DIR/（upstream keepalive）
#   3. nginx-worker-shutdown.inc           → 主配置同目录，并在主 nginx.conf 的 main
#      上下文（events 之前）补一行 include（worker_shutdown_timeout 不能放 conf.d）
#
# 幂等：目标文件内容一致时跳过拷贝；主配置已 include 时不重复插入；重复执行不改内容。
# dry-run 只打印计划，不写盘、不 reload（可非 root 预演）。
#
# 用法：
#   sudo bash deploy/install-nginx-grape-gateway.sh [--dry-run]
#
# 可配置环境变量（默认值即生产路径）：
#   NGINX_CONF_DIR   片段安装目录，默认 /etc/nginx/conf.d
#   NGINX_MAIN_CONF  主配置，默认 /etc/nginx/nginx.conf
#   NGINX_CMD        nginx 可执行文件，默认 nginx
#   NGINX_TEST_ARGS  追加给 `nginx -t` 的参数（测试/非标准 prefix 用）
#   NGINX_RELOAD_ARGS 追加给 `nginx -s reload` 的参数
#   NGINX_SKIP_RELOAD 设为 1 时只校验不 reload（测试/演练）
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONF_DIR="${NGINX_CONF_DIR:-/etc/nginx/conf.d}"
MAIN_CONF="${NGINX_MAIN_CONF:-/etc/nginx/nginx.conf}"
NGINX_CMD="${NGINX_CMD:-nginx}"
TEST_ARGS="${NGINX_TEST_ARGS:-}"
RELOAD_ARGS="${NGINX_RELOAD_ARGS:-}"
SKIP_RELOAD="${NGINX_SKIP_RELOAD:-0}"
GRAPE_ENV_FILE="${GRAPE_ENV_FILE:-/etc/grape/grape.env}"
TRUSTED_PROXY_IPS_DEFAULT="${TRUSTED_PROXY_IPS_DEFAULT:-127.0.0.0/8,::1}"
SHUTDOWN_LINE="include nginx-worker-shutdown.inc;"
OTEL_CONF="nginx-grape-otel.conf"
OTEL_MODULE="${NGINX_OTEL_MODULE:-auto}"
DRY_RUN=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    -h|--help) sed -n '2,31p' "$0"; exit 0 ;;
    *) echo "[gateway] 未知参数：$1" >&2; exit 2 ;;
  esac
  shift
done

BACKUP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/grape-nginx-install.XXXXXX")"
# 测试/校验的 stderr 落点必须每次唯一：固定路径（如 /tmp/grape-nginx-gateway-test.err）
# 在同机多用户/并发下发时会被他人占位，表现为 "Permission denied" 或读到别人的旧错误。
TEST_ERR="$(mktemp "${TMPDIR:-/tmp}/grape-nginx-gateway-test.XXXXXX.err")"
CREATED=()
BACKED_UP=()

cleanup() {
  rm -rf "$BACKUP_DIR"
  rm -f "$TEST_ERR"
}
trap cleanup EXIT

fail() {
  echo "[gateway] $*" >&2
  declare -F rollback_all >/dev/null 2>&1 && rollback_all
  exit 1
}

tighten_secret_file() {
  local path="$1" mode
  [ -f "$path" ] || fail "密钥文件不存在：$path"
  chmod 0640 "$path" || fail "收紧权限失败：$path"
  mode="$(stat -c '%a' "$path" 2>/dev/null || stat -f '%Lp' "$path" 2>/dev/null || true)"
  [ -n "$mode" ] || fail "无法读取权限，拒绝在未核验时继续：$path"
  case "${mode: -1}" in
    0) ;;
    *) fail "密钥文件仍对其他用户可访问（$path mode=${mode}），拒绝继续" ;;
  esac
  echo "[gateway] 已收紧权限：${path}（mode=${mode}）" >&2
}

# 记录备份（同一文件只备份一次）
backup_file() {
  local path="$1" dest="$BACKUP_DIR/$(basename "$1").bak"
  [ -f "$path" ] || return 0
  [ -f "$dest" ] && return 0
  cp -p "$path" "$dest" || fail "备份失败：$path"
  BACKED_UP+=("$path|$dest")
}

# 失败回滚：恢复备份 + 删除本次新建文件
rollback_all() {
  local pair path dest
  for pair in "${BACKED_UP[@]:-}"; do
    [ -z "$pair" ] && continue
    path="${pair%%|*}"
    dest="${pair##*|}"
    cp -p "$dest" "$path" && echo "[gateway] 已回滚：$path" >&2
  done
  for path in "${CREATED[@]:-}"; do
    [ -z "$path" ] && continue
    rm -f "$path" && echo "[gateway] 已删除本次下发：$path" >&2
  done
}

install_file() {
  local src="$1" dst="$2"
  [ -f "$src" ] || fail "缺少源文件：$src"
  if [ -f "$dst" ] && cmp -s "$src" "$dst"; then
    echo "[gateway] 已是目标状态：$dst"
    return 0
  fi
  if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] cp $src $dst"
    return 0
  fi
  if [ -f "$dst" ]; then backup_file "$dst"; else CREATED+=("$dst"); fi
  cp "$src" "$dst" || fail "拷贝失败：$src → $dst"
  echo "[gateway] 已写入 $dst"
}

nginx_supports_otel() {
  local build
  case "$OTEL_MODULE" in
    1|true|yes|on) return 0 ;;
    0|false|no|off) return 1 ;;
  esac
  build="$("$NGINX_CMD" -V 2>&1 || true)"
  build="$(printf '%s' "$build" | tr '[:upper:]' '[:lower:]')"
  case "$build" in
    *otel*|*opentelemetry*) return 0 ;;
  esac
  grep -qiE '^[[:space:]]*load_module[^;]*(otel|opentelemetry)' "$MAIN_CONF" 2>/dev/null && return 0
  return 1
}

ensure_main_include() {
  local tmp inserted=0
  if grep -qE "^[[:space:]]*include[[:space:]]+nginx-worker-shutdown\.inc;" "$MAIN_CONF"; then
    echo "[gateway] 主配置已 include worker_shutdown_timeout：$MAIN_CONF"
    return 0
  fi
  if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] 在 $MAIN_CONF 的 events 之前插入：$SHUTDOWN_LINE"
    return 0
  fi
  tmp="$(mktemp "$BACKUP_DIR/mainconf.XXXXXX")"
  awk -v inc="$SHUTDOWN_LINE" '
    !done && $0 ~ /^[[:space:]]*events[[:space:]]*\{/ { print "    " inc; done=1 }
    { print }
    END { if (!done) exit 3 }
  ' "$MAIN_CONF" > "$tmp" || fail "主配置未见 events 块，无法确定 main 上下文：$MAIN_CONF"
  backup_file "$MAIN_CONF"
  cat "$tmp" > "$MAIN_CONF" || fail "写入主配置失败：$MAIN_CONF"
  rm -f "$tmp"
  echo "[gateway] 已在 main 上下文插入：$SHUTDOWN_LINE"
}

PROXY_MARK_INC="nginx-grape-proxy-mark.inc"
PROXY_MARK_ENV="TRUSTED_PROXY_MARK"
generate_proxy_mark() {
  python3 -c 'import secrets;print(secrets.token_urlsafe(32))' 2>/dev/null \
    || head -c 32 /dev/urandom | base64 | tr -d '\n=+/'
}
env_proxy_mark() {
  local raw
  [ -f "$GRAPE_ENV_FILE" ] || return 1
  raw="$(sed -n "s/^[[:space:]]*${PROXY_MARK_ENV}=//p" "$GRAPE_ENV_FILE" | head -1 | tr -d "\"'")"
  [ -n "$raw" ] || return 1
  printf '%s' "$raw"
}
existing_proxy_mark() {
  local dst="$CONF_DIR/$PROXY_MARK_INC" mark=""
  [ -f "$dst" ] || return 0
  mark="$(sed -n 's/.*proxy_set_header X-Grape-Proxy-Mark "\(.*\)";.*/\1/p' "$dst" | head -1)"
  case "$mark" in ""|CHANGE_ME) return 0 ;; esac
  printf '%s' "$mark"
}
resolve_proxy_mark() {
  local mark
  mark="$(env_proxy_mark)" || mark=""
  if [ -n "$mark" ]; then
    echo "[gateway] 按 env 现值重建 $CONF_DIR/${PROXY_MARK_INC}（env 为权威，片段不另行生成）" >&2
  else
    mark="$(existing_proxy_mark)"
    [ -n "$mark" ] || mark="$(generate_proxy_mark)"
  fi
  printf '%s' "$mark"
}

write_proxy_mark_inc() {
  local mark="$1" dst="$CONF_DIR/$PROXY_MARK_INC"
  if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] 写入 ${dst}（X-Grape-Proxy-Mark）" >&2
    return 0
  fi
  if [ -f "$dst" ]; then backup_file "$dst"; else CREATED+=("$dst"); fi
  cat > "$dst" <<NGINX
proxy_set_header X-Grape-Proxy-Mark "$mark";
NGINX
  tighten_secret_file "$dst"
  echo "[gateway] 已写入 $dst" >&2
}

ensure_env_entry() {
  local key="$1" value="$2" dir tmp
  if [ -f "$GRAPE_ENV_FILE" ] && grep -qE "^[[:space:]]*${key}=.+" "$GRAPE_ENV_FILE"; then
    echo "[gateway] env 已有 ${key}，保留现值：$GRAPE_ENV_FILE"
    return 0
  fi
  if [ "$DRY_RUN" = "1" ]; then
    echo "[dry-run] 追加 $key 到 $GRAPE_ENV_FILE"
    return 0
  fi
  dir="$(dirname "$GRAPE_ENV_FILE")"
  mkdir -p "$dir" 2>/dev/null || fail "无法创建 ${dir}（需 root 写 ${dir}）"
  [ -w "$dir" ] || fail "$dir 不可写（需 root 写 ${dir}）"
  if [ -f "$GRAPE_ENV_FILE" ]; then
    backup_file "$GRAPE_ENV_FILE"
    tmp="$(mktemp "$BACKUP_DIR/env.XXXXXX")"
    grep -vE "^[[:space:]]*${key}=[[:space:]]*$" "$GRAPE_ENV_FILE" > "$tmp" || true
    cat "$tmp" > "$GRAPE_ENV_FILE" || fail "无法写入 ${GRAPE_ENV_FILE}（需 root 写 ${dir}）"
    rm -f "$tmp"
  else
    CREATED+=("$GRAPE_ENV_FILE")
  fi
  printf '%s=%s\n' "$key" "$value" >> "$GRAPE_ENV_FILE" || fail "无法写入 ${GRAPE_ENV_FILE}（需 root 写 ${dir}）"
  echo "[gateway] 已追加 $key → $GRAPE_ENV_FILE"
}

# ---- 前置检查 ----
[ -f "$HERE/nginx-grape-upstream.inc" ] || fail "缺少 $HERE/nginx-grape-upstream.inc"
[ -f "$HERE/nginx-grape-upstream-keepalive.inc" ] || fail "缺少 $HERE/nginx-grape-upstream-keepalive.inc"
[ -f "$HERE/nginx-worker-shutdown.inc" ] || fail "缺少 $HERE/nginx-worker-shutdown.inc"
[ -f "$MAIN_CONF" ] || fail "主配置不存在：$MAIN_CONF"
if [ "$DRY_RUN" = "0" ]; then
  mkdir -p "$CONF_DIR" 2>/dev/null || fail "无法创建 $CONF_DIR"
  [ -w "$CONF_DIR" ] || fail "$CONF_DIR 不可写（需 root/sudo）"
  [ -w "$MAIN_CONF" ] || fail "$MAIN_CONF 不可写（需 root/sudo）"
fi

echo "[gateway] 下发网关公共片段（dry_run=${DRY_RUN} conf_dir=${CONF_DIR} main_conf=${MAIN_CONF}）"

# ---- 拷贝片段 ----
install_file "$HERE/nginx-grape-upstream.inc" "$CONF_DIR/nginx-grape-upstream.inc"
install_file "$HERE/nginx-grape-upstream-keepalive.inc" "$CONF_DIR/nginx-grape-upstream-keepalive.inc"
install_file "$HERE/nginx-worker-shutdown.inc" "$(dirname "$MAIN_CONF")/nginx-worker-shutdown.inc"
if nginx_supports_otel; then
  install_file "$HERE/$OTEL_CONF" "$CONF_DIR/$OTEL_CONF"
else
  echo "[gateway] 未检测到 ngx_otel_module（nginx -V / load_module），跳过 ${OTEL_CONF}；如需启用：NGINX_OTEL_MODULE=1 重新执行" >&2
fi
PROXY_MARK="$(resolve_proxy_mark)"
[ -n "$PROXY_MARK" ] || fail "生成反代标记头密钥失败"
write_proxy_mark_inc "$PROXY_MARK"
ensure_env_entry TRUSTED_PROXY_IPS "$TRUSTED_PROXY_IPS_DEFAULT"
ensure_env_entry TRUSTED_PROXY_MARK "$PROXY_MARK"
if [ "$DRY_RUN" = "0" ]; then
  tighten_secret_file "$GRAPE_ENV_FILE"
fi
ensure_main_include

[ "$DRY_RUN" = "1" ] && { echo "[dry-run] 完成预演，未写盘、未 reload"; exit 0; }

# ---- nginx -t 守卫：失败回滚 ----
read -r -a TEST_ARGV <<< "$TEST_ARGS"
if ! "$NGINX_CMD" -t "${TEST_ARGV[@]}" 2>"$TEST_ERR"; then
  echo "[gateway] nginx -t 失败，回滚本次下发：" >&2
  cat "$TEST_ERR" >&2
  rollback_all
  exit 1
fi
echo "[gateway] nginx -t 通过"

if [ "$SKIP_RELOAD" = "1" ]; then
  echo "[gateway] NGINX_SKIP_RELOAD=1，跳过 reload"
  exit 0
fi
read -r -a RELOAD_ARGV <<< "$RELOAD_ARGS"
if ! "$NGINX_CMD" -s reload "${RELOAD_ARGV[@]}"; then
  echo "[gateway] reload 失败，回滚本次下发：" >&2
  rollback_all
  exit 1
fi
echo "[gateway] nginx 已 reload；建议核对：nginx -T | grep -E 'keepalive|worker_shutdown_timeout'"