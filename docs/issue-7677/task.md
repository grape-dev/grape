# Issue #7677 任务拆解

| 项 | 状态 | 落点 |
|---|---|---|
| 锁外候选字段批量预取 + runtime 守卫快照 | 完成 | `service.py` `_claim_review_rows` / `_claim_guard_snapshot` / `_active_session_snapshot` |
| 纯 Python 预筛有序队列（fail-closed） | 完成 | `service.py` `_claim_row_skip_reason` / `_claim_prepare_candidates` |
| 锁内批量复核 + 原子条件 UPDATE | 完成 | `service.py` `claim()` 非 bound 分支 |
| 门禁：逐候选 SQL 放大规则 | 完成 | `scripts/check_lock_heavy_ops.py` |
| 门禁：reset/checkout/am/format-patch/cherry-pick/clean 动词 | 完成 | `scripts/check_lock_heavy_ops.py` |
| baseline 与逐条 waive | 完成 | `configs/lock_heavy_ops_baseline.json` / `configs/lock_heavy_ops_waivers.md` |
| claim 锁内 SQL 预算测试 | 完成 | `tests/runtime/test_claim_lock_sql_budget.py` |
| 并发 / 串行槽 / 停放 / bound 回归 | 完成 | `tests/runtime/test_claim_concurrency.py` |
| 门禁正负样例 | 完成 | `tests/runtime/test_issue_7651_lock_heavy_ops.py` |
| repogit `_repo_lock` 行数下降 | 依赖 #7653 | 本单不改 repogit，blocked-by #7653/PR #4366 |