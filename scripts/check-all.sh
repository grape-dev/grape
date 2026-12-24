#!/bin/bash
# 解释器选择统一走 scripts/grape-python.sh（公共探测 helper）：守卫脚本 import 运行期
# 依赖（fastapi 等），解释器缺依赖会在门禁中途 ModuleNotFoundError；helper 按候选链
# 探测，全不可用时打印装包指引并 exit 1，本脚本据此中止。
PY="${PY:-$(bash "$(dirname "$0")/grape-python.sh")}" || exit 1
echo "=== Running all contract checks ==="
# Issue #7578：依赖清单驱动预检——审查/QA 环境只按声明装包，缺包会让 pytest 在收集阶段
# ImportError（rc=2）整轮中断，单点缺失掩盖其余用例结果，运维也拿不到「该补哪个包」。
# 同一条命令顺带守卫 install-worker.sh 的 WORKER_DEPS 未落后于 pyproject [worker] 声明。
"$PY" scripts/check_declared_deps.py --check-install-scripts || exit 1
./scripts/check-shared-versions.sh || exit 1
"$PY" scripts/check-i18n-keys.py || exit 1
# Issue #4239：调用方差集卡点——静态 t('<ns>.<key>') 必须在语言包有词条，
# 否则页面会渲染 key 原文（或回退到组件 DEFAULTS 中文）。check-i18n-keys 只比对
# zh/en 是否对称，检不出"调用处有、词条无"的缺口。
"$PY" scripts/check-i18n-usage.py || exit 1
"$PY" scripts/check-css-vars.py || exit 1
# Issue #4338：浏览器基线一致性 + 前端产物语法门禁（?. / ?? / ??= / ||= / &&=）。
# 产物未构建时只检查配置并 SKIP 产物扫描；CI / 部署构建后带 --require-artifacts。
"$PY" scripts/check_frontend_syntax_target.py || exit 1
# PR #3405 QA 缺口收口：入仓 shell HTML 的 <script> 开/闭标签平衡静态守卫。
# 修复前 dev 上孤儿 </script>（open 44/close 46）把 JS 正文序列化成页面文本，
# i18n 内联脚本永不执行——bundle/cache/i18n 三棘轮只锁版本号与指纹，探不出标签失衡。
"$PY" -m pytest -q tests/api/test_shell_html_script_balance.py || exit 1
"$PY" scripts/check-health-contract.py || exit 1
"$PY" scripts/check-secrets.py || exit 1
# Issue #5993 C 档：三类新机检先告警一周（--warn），期满去掉 --warn 转阻断。
"$PY" scripts/check_change_size.py --warn || exit 1
"$PY" scripts/check_metric_collectable.py --warn || exit 1
# Issue #536：危险 DDL 卡点——db_setup.py 新增 DROP/RENAME/MODIFY COLUMN 必须收口
# Issue #6575：diff 基线取被审 PR 的 base，不得用工位工作分支。来源优先级：
# 显式 GRAPE_PR_DIFF > pulls get 的 base.sha（缺则 base.ref）> 脚本回退仓库默认分支。
DDL_BASE="${GRAPE_PR_DIFF:-}"
DDL_BASE_SOURCE=pr_metadata
if [ -z "$DDL_BASE" ]; then
  _pr="${PR_NUMBER:-${GRAPE_PR_NUMBER:-}}"
  _owner="${REPO_OWNER:-${REPO_FULL_NAME%%/*}}"
  _repo="${REPO_NAME:-${REPO_FULL_NAME#*/}}"
  _grape="${GRAPE_CLI_BIN:-grape}"
  if [ -n "$_pr" ] && [ -n "$_owner" ] && [ -n "$_repo" ] \
     && command -v "$_grape" >/dev/null 2>&1; then
    DDL_BASE="$("$_grape" git-repo pulls get --owner "$_owner" --repo "$_repo" \
      --number "$_pr" --json-out 2>/dev/null \
      | "$PY" -c 'import sys,json; b=json.load(sys.stdin).get("base") or {}; print((b.get("sha") or b.get("ref") or "").strip())' 2>/dev/null)"
  fi
  [ -n "$DDL_BASE" ] || DDL_BASE_SOURCE=default_branch
fi
if [ -n "$DDL_BASE" ]; then
  "$PY" scripts/check-destructive-ddl.py --base "$DDL_BASE" --base-source "$DDL_BASE_SOURCE" || exit 1
else
  "$PY" scripts/check-destructive-ddl.py || exit 1
fi
# Issue #2227：grape CLI 能力漂移卡点——部署线必须支持 `git-repo commits --sha`
# （按分支/SHA 核验目标分支是否已实现）。无 grape 环境显式 SKIP 不误报；存在但缺
# `--sha` 时 FAIL 并输出实际版本与缺失项。可用 GRAPE_CLI_BIN 指定被测二进制。
"$PY" scripts/check_grape_cli_drift.py || exit 1
# Issue #7034：预装工具链基线一致性——Python 常量 / 安装与升级脚本（install-worker.sh、
# install-pull.sh）/ 镜像基镜像 / 随包轮子 / 启动核对的下限必须同源且不低于技能
# Prerequisites；带下限字面量的新安装入口没登记进闸门也会报未覆盖。
"$PY" scripts/check_runtime_baseline.py || exit 1
# Issue #2462 A3：跨域读查询名闭包——代码引用的 lib 函数与命名查询必须都在
# 目标域 public 模块的注册面内（lib 开关关闭时这类漂移在测试里不可见，
# 只会在三库三机切换时以 AttributeError/KeyError 暴露，因此做成静态门禁）。
"$PY" scripts/check_lib_query_names.py src || exit 1
# Issue #2479：禁止矩阵静态守卫——runtime/insight 域代码不得引用 mgmt remote
# 通道（MgmtServiceRemote / GsbClient("mgmt") / ServiceHttpClient("mgmt") /
# _PROVIDERS 裸访问）；运行时守卫见 src/kernel/gsb/provider.py::matrix_forces_lib。
"$PY" scripts/check_gsb_route_matrix.py || exit 1
# Issue #2504：跨域读清单棘轮门禁——src/ 跨域读点清单必须与基线快照一致
# （scripts/p4/read_inventory_baseline.json）。新增裸读/读点漂移即 FAIL；更新基线
# 须 `--update-baseline` 并在 PR 中说明理由（维护流程见
# docs/lib-3db/read-inventory-diff.md）。
"$PY" scripts/p4/scan_cross_domain_reads.py --check || exit 1
# Issue #3857：进程库连接棘轮（PG1）——runtime/insight 域代码用进程主库连接查本域表，
# 在 mgmt 进程里会撞 1146（engine-onboarding 读 agent_runtimes 即此族），静态跨域扫描按
# 「文件域 × 表归属」判不出来（两者同为 runtime）。此前只接在 rds_gate.sh（三库收口门禁），
# CI 的 check-all 完全不跑 → 新调用点可静默合入。基线按「文件 → 处数」允许下降、禁止上升。
"$PY" scripts/scan_pgconn.py --check || exit 1
# Issue #897：契约端点完整性卡点——核心工作流端点（/api/a2a、/api/tasks/* 等）
# 不得从 OpenAPI 契约丢失（v2.2.0 曾被子集落盘覆盖，CLI 命令组不渲染）。
# --require-baseline：基线快照（help/api/openapi-baseline.json）缺失时 FAIL，
# 版本间比对不再静默跳过（QA 审查修复项）。
"$PY" scripts/check-openapi-endpoints.py --require-baseline || exit 1
# Issue #2837（等价 #2783）：弃用期机制文档面门禁——与上一条构成双通道防绕过。
# 已挂牌端点必须在 help/api 与 docs/openapi 两处同步标注 Deprecated + 替代端点；
# --require-baseline 保证共享契约基线快照随仓携带（缺失即 FAIL，不静默空转）。
"$PY" scripts/check-api-docs.py --require-baseline || exit 1
# 跨库视图新鲜度（缺列 1054 / 视图多余列 / 孤儿视图 1146 / 列类型漂移；
# 缺视图默认只报告（owner-only 新表不卡门禁），需要跨域的表登记在 create-missing 清单；
# 未配置 DB_HOST 时跳过，配置了但连不上则失败）
"$PY" scripts/domain_view_freshness.py --check --skip-if-unavailable \
    --strict-owner --known-duplicates scripts/view_owner_known_duplicates.txt \
    --create-missing-tables scripts/view_create_missing_allowlist.txt \
    --narrowed-tables scripts/view_narrowed_allowlist.txt \
    --ignore-missing-tables scripts/view_ignore_missing_tables.txt || exit 1
# 四进程路由漂移：nginx 分流 vs 各进程实际路由（无 nginx/无进程时自动跳过）
if [ -f "${GRAPE_NGINX_CONF:-/etc/nginx/conf.d/grape.conf}" ]; then
  # --warmup：先预热 worker 包/安装包等重接口，避免部署刚重启时的冷启动超时被误判为 unreachable
  "$PY" scripts/probe/route_contract_probe.py --warmup || exit 1
else
  echo "[skip] route_contract_probe: nginx conf 不存在"
fi
# check-doc-redaction.py 是针对开源清洗分支（weekly-07-clean）的 docs 门禁：
# 内部周分支的 docs 合法保留内部信息，直接跑会整片报错，故全仓扫描只作开源合入前手工门禁：
#   "$PY" scripts/check-doc-redaction.py
# PR 门禁（2026-11-09 PR #1077 评审）：两条入口，让规则有真实执行点且不阻断历史存量：
#   1) GRAPE_PR_DIFF=<base-sha>：只扫 base..HEAD 的新增行（推荐，口径 = 只审本次引入）
#   2) GRAPE_PR_FILES="a.md b.js"：整文件扫描指定清单（文档专项排查用）
if [ -n "${GRAPE_PR_DIFF:-}" ]; then
  echo "--- doc-redaction (diff vs $GRAPE_PR_DIFF) ---"
  "$PY" scripts/check-doc-redaction.py --diff "$GRAPE_PR_DIFF" || exit 1
fi
if [ -n "${GRAPE_PR_FILES:-}" ]; then
  echo "--- doc-redaction (changed files) ---"
  # shellcheck disable=SC2086
  "$PY" scripts/check-doc-redaction.py --files $GRAPE_PR_FILES || exit 1
fi
# Issue #7146：会话临时根注入前的剩余空间预检、逐档回退复检、候选全不可用启动前
# fail-fast 的回归入口。本门禁与 CI 为逐文件清单，未登记即零命中；与 lint.yml 同名
# 步骤保持同一命令。
"$PY" -m pytest -q tests/runtime/test_issue_7146_session_tmpdir_space_preflight.py \
  tests/api/test_issue_7146_session_tmpdir_heartbeat_write.py || exit 1
# Issue #5030（PR #2751 增量复审 🔴 告警 F1 / REQ-D15）：任务 event_type 写侧权威值/
# 读侧兜底/claim 与 claim_by_tag 下发回填、运行时契约告警分级——本单新增/改写的三个
# 套件此前只在本机跑过，CI 与本门禁均无 pytest 入口，回归断言脱离看护。与
# .github/workflows/lint.yml 的同名单独步骤保持同一组命令。放置在前端缓存/语言包棘轮
# 之前：那组棘轮在既有基线上即失败并提前 exit，排在其后会让本单回归入口不可达。
"$PY" -m pytest -q tests/runtime/test_issue_5030_event_type_backfill.py \
                      tests/runtime/test_issue_3905_env_contract_completion.py \
                      tests/runtime/test_issue_2395_runtime_env_contract.py || exit 1
# Issue #6776（PR #3756 复审 Standards Required）：批量概览脚本与详情页 ai-fill
# 同源、真实写库/审计路径、OBS 对象缺失记失败、分类树不可判定中止、official
# description 同步守卫——此前只在本地跑过，本门禁与 CI 均无入口。与
# .github/workflows/lint.yml 的同名步骤保持同一命令。
"$PY" -m pytest -q tests/mgmt/test_issue6776_skill_overview_regeneration.py || exit 1
# PR #1377 复审 I-5：check-all 全绿 ≠ 守卫绿。两条前端缓存棘轮（页面模块 ?v= 冻结表、
# 语言包内容指纹/cacheVer 单调）与 node 前端用例此前不在本门禁内，导致「check-all exit 0」
# 掩盖了 head 上真实失败的守卫。此处纳入统一门禁。
"$PY" -m pytest -q tests/api/test_frontend_cache_version_ratchet.py \
                      tests/api/test_i18n_locale_cache_ratchet.py \
                      tests/api/test_frontend_bundle_source_ratchet.py \
                      tests/runtime/test_frontend_chinese_literal_ratchet.py \
                      tests/api/test_openapi_request_schema_drift.py || exit 1
# Issue #4000（PR #2206 复审 Required）：trace 中继入口断连收口此前只在本地跑过，
# CI/门禁无白名单入口——入口 ClientDisconnect→204、断连打点且不转发、正常上报零回归
# 三条不变量静默回归不可见。与相邻 relay（#3699/#3749）及 #4248 用例同组。
"$PY" -m pytest -q tests/runtime/test_issue_4000_trace_relay_client_disconnect.py \
                      tests/runtime/test_issue_3699_trace_relay_noise.py \
                      tests/runtime/test_issue_3749_trace_relay_observability.py \
                      tests/runtime/test_issue_3749_trace_relay_deploy_config.py \
                      tests/insight/test_issue_4248_faro_client_disconnect.py \
                      tests/api/test_issue_4248_api_error_classname.py || exit 1
# G-01（QA 第 6 轮守卫轴）：异步阻塞棘轮——db_lock 长扫描会让心跳/claim/complete
# 一起排队（实测 4 次复发为 nginx 504 + 引擎失联）。此前不在本门禁内，PR #1507
# 曾以 +28 新增形态绕过所有「守卫全绿」自述。请求路径新增读一律走
# src/kernel/bulk_read.reader()（免进程锁读通道）。
"$PY" scripts/check_async_blocking.py || exit 1
# Issue #4158：顶层同名定义门禁——同模块重复 def/class 会后者覆盖前者（通知链路
# 静默退回旧实现、reason=no_ctx 丢消息）。基线 0，扫描根缺失/解析失败显式 FAIL。
"$PY" scripts/check_duplicate_defs.py || exit 1
# [Provider 单一读口] Provider 两张表与运行域 runtime_credentials 的数据访问只允许
# 在 src/domains/mgmt/provider_credential_ref.py：admin/sandbox_providers.py 与
# routes/settings.py 出现 `FROM grape_t_sandbox_provider*` / `FROM runtime_credentials`
# 即失败（含 DELETE FROM；仓库内允许 SQL，模块外不允许）。语义回归见同批新增的
# 仓库契约 / admin-settings 组合用例。
"$PY" -m pytest -q tests/mgmt/test_provider_sql_convergence_gate.py || exit 1
# Issue #4158（PR #2077 复审 Optional）：F811 重定义棘轮——顶层同名门禁看不见 import
# 别名/局部重定义，全仓 72 处存量此前无任何门禁调用。基线入库，新增即失败。
# 退出码分类（Issue #6518）：2 = ruff 环境缺失 → 醒目 SKIP 并继续后续检查组
# （部署 venv 有 fastapi 无 ruff 时，环境缺失不得判成代码违规，也不得中断
# tests/js；SKIP 仍显式可见，不伪装通过）；1 = 代码违规 → 失败中断（fail-closed）。
# >>> f811-classify:begin
_gr_f811_classify() {
  case "$1" in
    0) return 0 ;;
    2) echo "[SKIP] F811 gate: ruff 环境缺失（退出码 2，非代码违规）——跳过 F811 检查，继续后续检查组" ;;
    *) echo "[FAIL] F811 gate 退出码 $1（代码违规或执行错误）" >&2; return 1 ;;
  esac
}
# <<< f811-classify:end
"$PY" scripts/check_f811.py
_f811_rc=$?
_gr_f811_classify "$_f811_rc" || exit 1
if command -v node >/dev/null 2>&1; then
  _rc=0
  for _f in tests/js/test_*.js; do
    node "$_f" >/dev/null || { echo "[FAIL] $_f" >&2; _rc=1; }
  done
  [ "$_rc" = 0 ] || exit 1
  echo "[ok] tests/js (node)"
else
  echo "[skip] tests/js: node 不可用"
fi
# smoke-admin.sh needs a running server (localhost:3000); run manually after deploy
# ./scripts/smoke-admin.sh
echo "=== Contract checks complete ==="
