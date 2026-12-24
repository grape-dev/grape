#!/usr/bin/env bash
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2
PY=${PY:-venv/bin/python}
OWNER=configs/table_ownership.json
BASE=docs/weekly-11/foreign-refs-allowlist.csv
rc=0
step() { echo; echo "=== $* ==="; }

step "R1-R7 架构约束"
python3 scripts/check-arch.py | tail -2 || rc=1

step "外域表引用棘轮（G4）"
python3 scripts/foreign_table_refs.py --owner-json "$OWNER" --baseline "$BASE" --check | tail -2 || rc=1

step "内部契约快照（P2）"
python3 scripts/gen_internal_contract.py --check | tail -2 || rc=1

step "依赖看板（P3）"
python3 scripts/gen_domain_dependency_board.py --check | tail -2 || rc=1

if [ "${1:-}" != "--quick" ]; then
  step "门禁测试（arch + contracts + scripts + 架构白名单精度）"
  "$PY" -m pytest tests/arch tests/contracts tests/scripts \
      tests/runtime/test_check_arch_whitelist_precision.py -q -p no:cacheprovider 2>&1 | tail -2 || rc=1
  git checkout -- src/api/frontend/shell/openapi.json 2>/dev/null || true
fi

step "未定义名棘轮（F821）"
"$PY" scripts/check_undefined_names.py || rc=1

step "进程库连接棘轮（PG1）"
python3 scripts/scan_pgconn.py --check | tail -2 || rc=1

step "归位候选（按收益排序，下一批从这里取）"
"$PY" scripts/rds_burndown.py --rank 2>&1 | head -10 || true

echo
if [ "$rc" = "0" ]; then echo "GATE: 全绿"; else echo "GATE: 有红项（见上面逐条）"; fi
exit "$rc"