#!/usr/bin/env bash
# S4-A：逐 issue 组实跑自带测试，逐文件记录 passed/failed（不汇总、不抽样）
set -u
cd /root/grape-oss || exit 1
OUT=/root/.hermes/state/s4-per-group-20261124.log
: > "$OUT"
run_one() {
  f="$1"
  [ -f "$f" ] || { echo "MISSING|$f" >> "$OUT"; return; }
  line=$(.venv/bin/python -m pytest -q -p no:cacheprovider "$f" 2>&1 | grep -E '^[0-9]+ (passed|failed)|passed|failed|error' | tail -1)
  echo "$f|$line" >> "$OUT"
}
while read -r f; do
  [ -z "$f" ] && continue
  run_one "$f"
done < /tmp/issue_tests.txt
echo "DONE" >> "$OUT"