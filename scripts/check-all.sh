#!/bin/bash
PY="${PY:-$(bash "$(dirname "$0")/grape-python.sh")}" || exit 1
echo "=== Running all contract checks ==="
./scripts/check-shared-versions.sh || exit 1
"$PY" scripts/check-i18n-keys.py || exit 1
"$PY" scripts/check-i18n-usage.py || exit 1
"$PY" scripts/check-css-vars.py || exit 1
"$PY" scripts/check_frontend_syntax_target.py || exit 1
"$PY" -m pytest -q tests/api/test_shell_html_script_balance.py || exit 1
"$PY" scripts/check-health-contract.py || exit 1
"$PY" scripts/check-secrets.py || exit 1
"$PY" scripts/check_change_size.py --warn || exit 1
"$PY" scripts/check_metric_collectable.py --warn || exit 1
"$PY" scripts/check-destructive-ddl.py || exit 1
"$PY" scripts/check_grape_cli_drift.py || exit 1
"$PY" scripts/check_lib_query_names.py src || exit 1
"$PY" scripts/check_gsb_route_matrix.py || exit 1
"$PY" scripts/p4/scan_cross_domain_reads.py --check || exit 1
"$PY" scripts/scan_pgconn.py --check || exit 1
"$PY" scripts/check-openapi-endpoints.py --require-baseline || exit 1
"$PY" scripts/check-api-docs.py --require-baseline || exit 1
"$PY" scripts/domain_view_freshness.py --check --skip-if-unavailable \
    --strict-owner --known-duplicates scripts/view_owner_known_duplicates.txt \
    --create-missing-tables scripts/view_create_missing_allowlist.txt \
    --narrowed-tables scripts/view_narrowed_allowlist.txt \
    --ignore-missing-tables scripts/view_ignore_missing_tables.txt || exit 1
if [ -f "${GRAPE_NGINX_CONF:-/etc/nginx/conf.d/grape.conf}" ]; then
  "$PY" scripts/probe/route_contract_probe.py --warmup || exit 1
else
  echo "[skip] route_contract_probe: nginx conf 不存在"
fi
if [ -n "${GRAPE_PR_DIFF:-}" ]; then
  echo "--- doc-redaction (diff vs $GRAPE_PR_DIFF) ---"
  "$PY" scripts/check-doc-redaction.py --diff "$GRAPE_PR_DIFF" || exit 1
fi
if [ -n "${GRAPE_PR_FILES:-}" ]; then
  echo "--- doc-redaction (changed files) ---"
  "$PY" scripts/check-doc-redaction.py --files $GRAPE_PR_FILES || exit 1
fi
"$PY" -m pytest -q tests/runtime/test_issue_7146_session_tmpdir_space_preflight.py \
  tests/api/test_issue_7146_session_tmpdir_heartbeat_write.py || exit 1
"$PY" -m pytest -q tests/runtime/test_issue_5030_event_type_backfill.py \
                      tests/runtime/test_issue_3905_env_contract_completion.py \
                      tests/runtime/test_issue_2395_runtime_env_contract.py || exit 1
"$PY" -m pytest -q tests/mgmt/test_issue6776_skill_overview_regeneration.py || exit 1
"$PY" -m pytest -q tests/api/test_frontend_cache_version_ratchet.py \
                      tests/api/test_i18n_locale_cache_ratchet.py \
                      tests/api/test_frontend_bundle_source_ratchet.py \
                      tests/runtime/test_frontend_chinese_literal_ratchet.py \
                      tests/api/test_openapi_request_schema_drift.py || exit 1
"$PY" -m pytest -q tests/runtime/test_issue_4000_trace_relay_client_disconnect.py \
                      tests/runtime/test_issue_3699_trace_relay_noise.py \
                      tests/runtime/test_issue_3749_trace_relay_observability.py \
                      tests/runtime/test_issue_3749_trace_relay_deploy_config.py \
                      tests/insight/test_issue_4248_faro_client_disconnect.py \
                      tests/api/test_issue_4248_api_error_classname.py || exit 1
"$PY" scripts/check_async_blocking.py || exit 1
"$PY" scripts/check_duplicate_defs.py || exit 1
"$PY" -m pytest -q tests/mgmt/test_provider_sql_convergence_gate.py || exit 1
_gr_f811_classify() {
  case "$1" in
    0) return 0 ;;
    2) echo "[SKIP] F811 gate: ruff 环境缺失（退出码 2，非代码违规）——跳过 F811 检查，继续后续检查组" ;;
    *) echo "[FAIL] F811 gate 退出码 $1（代码违规或执行错误）" >&2; return 1 ;;
  esac
}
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
echo "=== Contract checks complete ==="
