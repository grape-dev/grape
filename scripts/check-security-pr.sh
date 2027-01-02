#!/usr/bin/env bash
# 固定安全检查命令：分支安全/密钥/轮换/迁移相关最小回归集。
# 用法: scripts/check-security-pr.sh [base-ref]   (默认 origin/dev)
# 说明：check_async_blocking 等存量基线门禁若失败，单独报告当前扫描值与 baseline 文件值，
# 不把它写成「dev 既有失败 287/282」的固定口径，也不为通过放宽 baseline。
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1
BASE="${1:-origin/dev}"

PY="${GRAPE_PYTHON:-}"
if [ -z "$PY" ]; then
  for cand in "$ROOT/.venv/bin/python" \
              "$HOME/grape/grape/.venv/bin/python" \
              "$(command -v python3 || true)"; do
    if [ -n "$cand" ] && [ -x "$cand" ] && \
       "$cand" -c "import sys, fastapi; assert sys.version_info >= (3, 10)" >/dev/null 2>&1; then
      PY="$cand"; break
    fi
  done
fi
if [ -z "$PY" ]; then
  echo "[FATAL] 找不到 Python>=3.10 且可 import fastapi 的解释器；请设 GRAPE_PYTHON=/path/to/python" >&2
  exit 2
fi
echo "[security-pr] python=$PY base=$BASE"

FAIL=0
run_required() {
  local name="$1"; shift
  echo "=== $name"
  if "$@"; then
    echo "[OK] $name"
  else
    echo "[FAIL] $name"
    FAIL=1
  fi
}

run_required "import src.api.main" "$PY" -c "import src.api.main; print('import OK')"
run_required "check_undefined_names" "$PY" scripts/check_undefined_names.py
run_required "check_duplicate_defs" "$PY" scripts/check_duplicate_defs.py
run_required "check_f811" "$PY" scripts/check_f811.py
run_required "check_db_lock_external_io" "$PY" scripts/check_db_lock_external_io.py
run_required "check-arch" "$PY" scripts/check-arch.py
run_required "check-secrets" "$PY" scripts/check-secrets.py
run_required "check-doc-redaction" "$PY" scripts/check-doc-redaction.py --diff "$BASE"
run_required "check-openapi-endpoints" "$PY" scripts/check-openapi-endpoints.py --require-baseline
run_required "check-api-docs" "$PY" scripts/check-api-docs.py --require-baseline
run_required "check_gsb_route_matrix" "$PY" scripts/check_gsb_route_matrix.py
run_required "descriptor_drift" "$PY" scripts/engine_descriptor_drift.py
run_required "sandbox_manifest_drift" "$PY" scripts/sandbox_manifest_drift.py

run_required "security core pytest" "$PY" -m pytest -q \
  tests/kernel/test_security_db_source.py \
  tests/kernel/test_security_hot_reload.py \
  tests/kernel/test_security_key_rotation.py \
  tests/kernel/test_credential_key_separation.py \
  tests/kernel/test_credential_derived_read_gate.py \
  tests/kernel/test_user_jwt_pool_validation.py \
  tests/kernel/test_migration_011_unlisted_scan.py \
  tests/kernel/test_migration_011_mysql_topology.py \
  tests/api/test_admin_jwt_separation.py \
  tests/api/test_security_rotation_wiring.py \
  tests/api/test_security_review_fixes.py \
  tests/mgmt/test_admin_whitelist_user_crud.py

# dev 基线既有门禁：单独报告，避免把基线债与分支回归混在一起。
echo "=== baseline-aware: check_async_blocking"
if "$PY" scripts/check_async_blocking.py >/tmp/check_async_blocking.security_pr.log 2>&1; then
  echo "[OK] check_async_blocking"
else
  tail -3 /tmp/check_async_blocking.security_pr.log
  BASELINE=$("$PY" -c "import json;print(json.load(open('configs/async_blocking_baseline.json')).get('total','?'))" 2>/dev/null || echo "?")
  echo "[BASELINE] check_async_blocking 失败：当前扫描值见上，基线文件 configs/async_blocking_baseline.json total=${BASELINE}（存量基线漂移不得通过放宽基线掩盖）"
fi

if [ "$FAIL" -ne 0 ]; then
  echo "[security-pr] FAILED (see above)"
  exit 1
fi
echo "[security-pr] PASSED"
