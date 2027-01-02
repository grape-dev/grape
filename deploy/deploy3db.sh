#!/usr/bin/env bash
# 记录部署起点：用于事后校验每个进程确实是在本次部署之后启动的。
# 只看端口 200 会被「脚本没重启、旧进程还在应答」骗过去 —— 2026-11-15 就是这样
# 连续多轮以为部署成功（116 上 systemd 托管后本脚本直接退出，旧代码一直在跑）。
_DEPLOY_T0=$(date +%s)
# 三库独立模式：一套独立实例（38081 前端+API / 38082 event / 38083 worker / 38084 insight）
# 库：stage 三库（grape_stage_mgmt / grape_stage_runtime / grape_stage_insight），
#     由 GRAPE_DOMAIN_LIB=1 + GRAPE_DSN_* 指定，互不干扰生产（38081-38084）。
set -u

# 已被 systemd 托管时禁止执行本脚本：nohup 进程杀不干净 / Restart=always 会再拉一遍，
# 两边抢同一端口 → address already in use，只有一个能绑上，另一个静默空转。
# 切换/回滚方法见 scripts/install-grape-systemd.sh。
# 只有「单元真的在运行」才与本脚本冲突（两边抢同一端口）。
# 仅 enabled、但当前 inactive 的单元不该阻止本脚本 —— 那只是「开机自启已登记」，
# 本机曾因此被误判，脚本静默退出、旧进程继续应答，看起来部署成功其实没重启。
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
# 运行中的 systemd 单元 → 本脚本作为统一部署入口，内部改用 systemctl restart。
# 不再「检测到就退出」：那样脚本静默空跑、旧进程继续应答，看起来部署成功其实没重启。
_SYSTEMD_MODE=0
if [ "$_units_on" = "1" ]; then
  _SYSTEMD_MODE=1
  echo "[3db] systemd 模式：将通过 systemctl restart grape@{mgmt,event,worker,insight} 部署"
  echo "[3db] （回到 nohup 方式: systemctl disable --now grape@{mgmt,event,worker,insight}）"
fi
# 本 checkout 根：脚本常被复制/软链到 ~/deploy3db.sh，那时 dirname/.. 会算成家目录。
# REPO / PY / cd / 前端构建 / 技能镜像必须共用这同一个解析结果，否则主流程仍指向家目录。
_self_candidate="$(readlink -f "$(dirname "$0")/.." 2>/dev/null || true)"
_SELF="$_self_candidate"
_is_checkout() { [ -d "$1/src/api/frontend/app" ]; }
if ! _is_checkout "$_SELF"; then
  _pwd_real="$(readlink -f "${PWD:-/}" 2>/dev/null || echo /)"
  _fallback=""
  for _c in /home/*/grape-new-version2; do
    _c="$(readlink -f "$_c" 2>/dev/null)" || continue
    _is_checkout "$_c" || continue
    # 优先选调用者自己的 checkout（$PWD 在它下面）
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

# 引擎探测需要 HOME 与 CLI 搜索路径：hermes/opencode 装在用户目录下
# （~/.local/bin、~/.local/npm-global/bin）。缺 HOME 时探测把引擎判成 healthy=0，
# worker 认领闸门会永久拒绝（116 实测：claim_by_tag ... no verified executor，每 3s 刷屏）。
export HOME="${HOME:-/root}"
export PATH="$HOME/.local/bin:$HOME/.local/npm-global/bin:$HOME/.local/share/pnpm:/usr/local/bin:$PATH"

_MODS="grape_server grape_event_server grape_worker_server grape_insight_server"

stop_ports() {
  # 1) 按 pid 文件停：覆盖「起了但没绑端口」的进程（只按端口 kill 会漏掉它们，
  #    残留进程随后抢端口 → address already in use → 新进程起不来，116 踩过两次）
  for role in mgmt event worker insight; do
    f="/home/grape/$role.pid"
    [ -f "$f" ] && { kill "$(cat "$f")" 2>/dev/null; rm -f "$f"; }
  done
  # 2) 按监听端口兜底
  for port in 38081 38082 38083 38084; do
    pid=$(ss -tlnp 2>/dev/null | awk -v p=":$port" '$4 ~ p {print $NF}' | grep -oP 'pid=\K[0-9]+' | head -1)
    [ -n "${pid:-}" ] && kill "$pid" 2>/dev/null
  done
  sleep 2
  # 3) 按模块名清孤儿（含未绑端口的），顽固不走的 SIGKILL
  for mod in $_MODS; do
    for pid in $(pgrep -f "uvicorn src.api.$mod:app" 2>/dev/null); do kill "$pid" 2>/dev/null; done
  done
  sleep 2
  for mod in $_MODS; do
    for pid in $(pgrep -f "uvicorn src.api.$mod:app" 2>/dev/null); do kill -9 "$pid" 2>/dev/null; done
  done
  sleep 1
  # 4) 断言端口已释放，否则后续启动必然撞 address already in use
  for port in 38081 38082 38083 38084; do
    ss -tln 2>/dev/null | grep -q ":$port " && echo "[3db] WARN: port $port still bound after stop"
  done
}

start_one() {
  role=$1; module=$2; port=$3; mport=$4; dsn=$5
  # 谁跑本域迁移（与 scripts/grape-systemd-run.sh 同一口径）：runtime 表只由 event 跑，
  # worker 与 event 共库不重复下发 DDL；mgmt / insight 各自跑本域。缺这一步时
  # 四个进程都拿不到 owner → run_domain_migrations() 早退 → runtime 域迁移无人执行。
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
  # 主库也指向该角色的 stage 库（三库模式下进程主库=本域库，*_any 原语再走各自 DSN）
  _c=${dsn#mysql://}; _u=${_c%%:*}; _r=${_c#*:}; _p=${_r%%@*}; _hp=${_r#*@}
  _h=${_hp%%:*}; _pp=${_hp#*:}; _pp=${_pp%%/*}; _d=${_hp#*/}
  if [ "$role" = "mgmt" ]; then
    export GRAPE_AUTHZ_GLOBAL="${GRAPE_AUTHZ_GLOBAL:-shadow}"
  else
    unset GRAPE_AUTHZ_GLOBAL
  fi
  DEVOPS_DB_HOST="$_h" DEVOPS_DB_PORT="$_pp" DEVOPS_DB_USER="$_u" \
  GRAPE_AUTHZ_MODE="${GRAPE_AUTHZ_MODE:-shadow}" \
  DEVOPS_DB_PASSWORD="$_p" DEVOPS_DB_NAME="$_d" \
  METRICS_ADDR="127.0.0.1:$mport" GRAPE_SERVICE_NAME="$role" \
  GRAPE_MIGRATION_OWNER="$_mig_owner" GRAPE_DOMAIN_LIB="1" \
  GRAPE_OTLP_ENDPOINT="http://127.0.0.1:4317" GRAPE_TRACE_SERVICE="grape-$role" \
  GRAPE_TRACE_RATIO="0.5" \
  nohup "$PY" -m uvicorn "$module:app" --host 0.0.0.0 --port "$port" --workers 1 --no-proxy-headers \
    >> "$LOGS/$role.log" 2>&1 &
  echo $! > "/home/grape/$role.pid"
}

# Issue #3764：重启前先校验网关 /api/runtime* 上游归属，错配（如 127.0.0.1:8181）
# 会让 claim/install 405/502 且 error 日志刷屏；非 0 一律中止部署。
if ! "$PY" scripts/verify_nginx_upstream.py; then
  echo "[3db] FAIL: 网关 /api/runtime* 上游归属校验未通过（见上），已中止部署。" >&2
  echo "[3db]       可用 GRAPE_NGINX_CONF 指定待检的网关配置；过渡端口用 GRAPE_PROCESS_PORTS。" >&2
  exit 1
fi

if [ "$_SYSTEMD_MODE" = "1" ]; then
  # 单元自己负责拉起进程（Restart=always / 启动顺序），这里只触发重启并等健康。
  # 三库 DSN 已在文件头 source 过（.grape-rds-stage.env），unit 侧另有 GRAPE_3DB_ENV drop-in。
  # 四个 unit 互不依赖，并行重启：串行时后一个要等前一个完全起来（mgmt 的迁移
  # 往往十几秒），整轮部署被它拖住。并行后总耗时≈最慢的那个。
  _rst_fail=0
  for _r in mgmt event worker insight; do
    ( systemctl restart "grape@$_r" || exit 9 ) &
  done
  # 非默认租户的 agent unit（如 grape-<tenant>-worker）不在 grape@ 模板里，
  # 原来只有这四行重启 → 租户 agent 会连续跑十几天旧代码，而代码同步是成功的，
  # 于是"改了代码却没生效"表现为远端症状（实例：租户 agent 仍在跑旧模块
  # 从昨天 21:36 起没重启过，skill 自愈补丁根本没加载）。这里把所有 active 的
  # grape-*.service 一并重启，跑在旧代码上的租户 agent 不再被漏掉。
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
# 启动瞬态：进程可能仍在迁移/建连（2026-11-15 116 的 insight 卡在连接池初始化之后
# 两分钟不监听端口，重启一次即好）。先等一轮，仍不齐就对没起来的角色单独重启一次再等一轮。
# 探活并行：四个端口同时打，单轮耗时 ≈ 最慢的一次（原来串行 4×2s，且每轮还要 sleep 2s）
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
# 等待分层：event/worker/insight 冷启动约 10s，mgmt 的 lifespan 要跑迁移 + scene/skill sync +
# 引擎探测，实测可到 60s 以上。用同一窗口要么把整轮拖到一分钟，要么把「正在启动」误判成故障。
# 因此：先等 20s 看四个是否齐；仍缺且**只缺 mgmt** 时，再单独给它 40s，并在就绪后回报耗时。
_wait_healthy() {
  local i up
  for i in $(seq 1 40); do          # 40 × 0.5s = 20s
    up=$(_healthy_pids)
    [ "$up" -eq 4 ] && return 0
    sleep 0.5
  done
  # 只缺 mgmt 是已知的慢启动，单独多等一轮（不等其它三个）
  local mgmt_up=0 p
  for p in 38082 38083 38084; do
    path=/health
    curl -s -m 1 -o /dev/null "http://127.0.0.1:$p$path" 2>/dev/null && mgmt_up=$((mgmt_up+1))
  done
  if [ "$mgmt_up" -eq 3 ]; then
    echo "[3db] 三个快角色已就绪，mgmt 仍在启动（迁移/sync/probe，已知约 60s）"
    for i in $(seq 1 80); do        # 再给 mgmt 40s
      curl -s -m 1 -o /dev/null "http://127.0.0.1:38081/api/health" 2>/dev/null && return 0
      sleep 0.5
    done
  fi
  return 1
}
if _wait_healthy; then
  echo "[3db] all 4 processes healthy"
else
  # 谁没起来：并行探一遍，只重启缺的那几个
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

# authz 对账（只加不删）：部署后以 mgmt 事实补齐 subject/组织角色；失败只告警。
# 全量清理（--apply，含撤销）不进部署，人工确认后执行。
if [ -f scripts/authz_reconcile.py ]; then
  echo "[3db] authz reconcile (only-add) ..."
  if GRAPE_AUTHZ_DSN="$GRAPE_DSN_MGMT" "$PY" scripts/authz_reconcile.py --only-add --apply; then
    echo "[3db] authz reconcile done"
    # Re-run startup legacy-key backfill after owner bindings exist.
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

# 前端构建：static-dist/ 是构建产物且被 gitignore，只同步 src 不会更新它。
# 产物缺失或落后时，index.html 里新引用的 view 会 404 → SPA fallback 返回 index.html →
# 浏览器按 module script 严格校验 MIME，报 "Expected a JavaScript-or-Wasm module script"。
_APP="$_SELF/src/api/frontend/app"
_DIST="$_SELF/src/api/frontend/static-dist/viewjs"
# Issue #4338：以「哨兵文件」判已构建，空目录/半套产物不算（与门禁 / resolver 同口径）
_VUE_SENTINEL="$_SELF/src/api/frontend/static-dist/index.html"
# Issue #4338：legacy shell js 的转译产物（/static/js 挂的就是它），同样不随 git 同步
_SHELL_SRC="$_SELF/src/api/frontend/shell/js"
_SHELL_DIST="$_SELF/src/api/frontend/shell-dist/js"
_SHELL_SENTINEL="$_SHELL_DIST/api.js"
if [ ! -f "$_SHELL_SENTINEL" ] || [ ! -f "$_VUE_SENTINEL" ]; then
  _fe_missing=1
else
  _fe_missing=0
fi
# npm 常装在 checkout 属主的用户目录（~/.local/node/bin），root 跑部署时 PATH 里看不到它；
# 用 root 自带的 /usr/bin/npm 又可能指向不存在的 node。按属主补 PATH 最稳。
_self_owner=$(stat -c %U "$_SELF" 2>/dev/null || echo root)
for _nbin in "/home/$_self_owner/.local/node/bin" "/home/$_self_owner/.nvm/versions/node/"*/bin; do
  [ -x "$_nbin/npm" ] && PATH="$_nbin:$PATH"
done
export PATH
if [ -d "$_APP/node_modules" ] && command -v npm >/dev/null 2>&1; then
  _stale=$_fe_missing
  if [ "$_stale" = "0" ]; then
    # 源码目录里有比产物更新的文件（新增/修改视图）才算落后
    [ -n "$(find "$_APP/src" -type f -newer "$_VUE_SENTINEL" -print -quit 2>/dev/null)" ] && _stale=1
    [ -n "$(find "$_SHELL_SRC" -type f -newer "$_SHELL_SENTINEL" -print -quit 2>/dev/null)" ] && _stale=1
  fi
  if [ "$_stale" = "1" ]; then
    echo "[3db] frontend: 源码比产物新，开始构建"
    if ( cd "$_APP" && npm run build >/tmp/grape-fe-build.log 2>&1 ); then
      echo "[3db] frontend: 构建完成（$(ls "$_DIST" 2>/dev/null | wc -l) 个 view，$(ls "$_SHELL_DIST" 2>/dev/null | wc -l) 个 shell js）"
      # Issue #4338：产物语法门禁——构建成功但产物仍含 ?. / ??= 时，Chrome<80
      # 整页 SyntaxError。构建线必须 fail-loud，而不是部署一版打不开的页面。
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
  # Issue #4338：没有 npm 无法构建时，必须已有转译产物；否则 /static/js 会回退源码，
  # 把带 ?. / ??= 的 legacy js 原样下发（正是本单要消除的整页 SyntaxError）→ fail-loud。
  if [ ! -f "$_SHELL_SENTINEL" ]; then
    echo "[3db] FAIL: 无 node_modules 或 npm，且缺少 legacy shell 转译产物（$_SHELL_SENTINEL），部署中止" >&2
    echo "        请先在有 npm 的环境构建：cd src/api/frontend/app && npm ci && npm run build" >&2
    exit 1
  fi
  echo "[3db] WARN: 无 node_modules 或 npm，沿用既有产物（无法重新构建）"
fi

# 技能树镜像：引擎物化技能读的是 <checkout>/.grape/skills，不是仓库根的 skills/。
# 本脚本只部署当前 checkout，同机其它租户 checkout（如 orgtest）不会自己更新 ——
# 缺了就会被一致性门禁判「bound skill not materialized」而拒绝执行任务。
# 镜像用「备份目标 → 合并覆盖」而不是 rsync --delete：租户侧可能有本机自建文件，
# 直接删除不可恢复；cp 回退也保持同样的合并语义，两条路径行为一致。
_mirror_dir() {
  _src=$1; _dst=$2; _dst_owner=$3
  [ -d "$_src" ] || return 0
  mkdir -p "$_dst" || return 1
  rm -rf "$_dst.bak" 2>/dev/null
  cp -a "$_dst/." "$_dst.bak/" 2>/dev/null || true
  _rc=0
  if command -v rsync >/dev/null 2>&1; then
    # --checksum：同大小同 mtime 但内容不同时也必须覆盖（默认 size+mtime 会漏同步）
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
  # 必须用 readlink -f 比较：cd+pwd 在软链 checkout 下返回解析后的路径，会和 _SELF 不等，
  # 于是把自己也当成"其它 checkout"镜像一遍（同源同目标，无害但多余）。
  [ "$(readlink -f "$_co")" = "$_SELF" ] && continue
  _own=$(stat -c %U "$_co" 2>/dev/null || echo root)
  if _mirror_dir "$_SELF/.grape/skills" "$_co/.grape/skills" "$_own"; then
    echo "[3db] skills mirrored -> $_co（$(find "$_co/.grape/skills" -type f 2>/dev/null | wc -l) 文件，备份 $_co/.grape/skills.bak）"
  else
    echo "[3db] WARN: skills 镜像失败 -> $_co（备份仍保留在 $_co/.grape/skills.bak）" >&2
  fi
  # 前端产物同样不随源码同步（gitignore），租户 checkout 需要同一份 view 才能正常出页面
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
  # Issue #4338：shell js 转译产物同理（缺它则该 checkout 回退下发带 ?. 的源码）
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
# 每个模块必须恰好一个进程：多实例会抢同一端口，只有一个绑得上，另一个静默空转
for mod in $_MODS; do
  # pgrep -c 在没有匹配时自己就输出 0 并以 0 退出，不能再 `|| echo 0`（会变成两行）
  n=$(pgrep -cf "uvicorn src.api.$mod:app" 2>/dev/null); [ -z "$n" ] && n=0
  [ "$n" -ne 1 ] && echo "[3db] WARN: $mod 进程数=$n（期望 1）"
done
# 启动时间校验：进程必须是本次部署之后才起来的，否则说明它根本没被重启（还在跑旧代码）。
# 端口 200 不能证明代码是新的 —— 旧进程也 200。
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

# agent 执行进程必须来自本部署目录：旧代码目录残留的 agent 会抢到任务、却跑旧逻辑
# （不建引擎会话、零消息），事件层随后判 failed —— 2026-11-15 在 116 上复现过。
for pid in $(pgrep -f "python.*-m src.domains.runtime.engine.agent" 2>/dev/null); do
  # 判据用 working directory 而不是解释器路径：venv 允许复用（非默认租户就是复用旧 venv
  # 跑新代码），真正决定跑哪份代码的是进程的 cwd。
  _cwd=$(readlink "/proc/$pid/cwd" 2>/dev/null || echo "")
  _argv0=$(tr '\0' '\n' < "/proc/$pid/cmdline" 2>/dev/null | head -1)
  case "$_cwd" in
    "$REPO"|"$REPO"/*|*grape-new-version2*) : ;;
    *)
      echo "[3db] WARN: agent pid=$pid 工作目录不在部署目录：$_cwd（旧代码残留，会抢任务但不执行）"
      ;;
  esac
done