# Spec — Issue #5985 check-doc-redaction.py --diff 缺 base 参数时静默通过

> 来源：Issue #5985（后台反馈 id=24136，qa / openspec-pr-reviewer 1.4.0 提交）。本文件为开发侧落地副本。

## 目标

`scripts/check-doc-redaction.py --diff` 在未提供 base 引用时不再空扫通过：缺参即失败，并在通过时回显本次扫描的 diff 范围与文件/新增行数。

## 现状（缺陷）

- `main()` 对 `--diff` 缺参回落 `HEAD~1`（`scripts/check-doc-redaction.py:157`）：
  - PR 门禁的真实基线是 PR base，`HEAD~1` 只覆盖最后一次提交，多处提交的 PR 会漏扫前面提交引入的敏感值；
  - 回落到不存在的引用时报 `FAILED`，但工人手工执行、浅克隆单提交仓库等场景仍可能得到「OK 且零扫描」的绿灯。
- 通过输出固定为 `docs-redaction: OK（无内部凭据/账号/资产/运维信息）`，无法区分「扫了 0 个文件」与「扫了 N 个文件无命中」，门禁绿得没有信息量。

## 范围

- In：`scripts/check-doc-redaction.py` 的 `--diff` 分支参数校验、`scan_diff` 统计与输出回显；`tests/` 根目录回归用例（可由 `unittest discover -s tests` 直接发现）；本目录 spec/plan/task。
- Out：`PATTERNS` 规则表、`--files` / `--dir` 两条入口的行为、`scripts/check-all.sh` 的调用口径（其已确保 `GRAPE_PR_DIFF` 非空才调用）。

## 验收

1. `python3 scripts/check-doc-redaction.py --diff` → rc=2，stderr 给出用法，不输出 OK。
2. `--diff ""`（空 base）→ rc=2，同上。
3. `--diff <base>` 有命中 → rc=1，列出命中行，并回显扫描范围。
4. `--diff <base>` 无命中 → rc=0，回显 `diff <base>..HEAD 扫 N 个文件 / M 行新增`；零文件时同样回显 0，空扫可辨。
5. `--diff <无效引用>` → rc=2，`FAILED (cannot compute diff ...)`。
6. 新增回归用例在 `python3 -m unittest discover -s tests -p "test_*.py"` 与 `pytest` 下通过。