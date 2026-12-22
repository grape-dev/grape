# Issue #7677 方案设计

## claim 批量化

`src/domains/runtime/engine/service.py`：

- `_claim_review_rows(cursor, ids)`：一条 `SELECT` 按 ID 集合读
  `status/runtime_id/pool_agent_type/pool_engine_ids/pool_engine_uids/pool_selector/
  issue_session_id/agent_session_id`。
- `_claim_guard_snapshot(cursor, runtime_id)`：`engine_uid`、`load_engine_tags`、
  `_disk_guard_decision` 各一次。
- `_active_session_snapshot(cursor)`：一条快照，按 `_session_serial_conds_split` 的两支互斥
  口径拆成 issue/agent 集合。
- `_claim_row_skip_reason(row, runtime_id, allow_broadcast, snapshot)`：纯 Python 判定
  状态/路由/广播/selector/磁盘/名单/uid/会话串行槽，锁外预筛与锁内复核共用。
- `_claim_prepare_candidates`：锁外取数 + 快照 + 预筛；异常返回空队列（fail-closed）。
- `claim()` 锁内：`_claim_review_rows(c, _cand)` + `_active_session_snapshot(c)` 后逐候选
  纯 Python 复核，首个通过者执行既有条件 UPDATE；失败内存顺延。

磁盘判定与候选无关，锁外按 runtime 记账一次；锁内复核不再重复计数。

## 门禁

`scripts/check_lock_heavy_ops.py`：

- `GIT_HEAVY_VERBS` 增加 `reset/checkout/am/format-patch/cherry-pick/clean`；
- `_per_candidate_sql_labels`：锁块内 `for` 循环体里 `SELECT ... FROM agent_tasks
  WHERE id=?` 记 `per_candidate_sql`；认领成功后的 `SELECT event_seq` 属固定尾查，不记。

`configs/lock_heavy_ops_baseline.json` 收紧为 claim 之外的存量；每条在
`configs/lock_heavy_ops_waivers.md` 登记触发频率、失败行为、不能外移原因、可观测指标。

## repogit 侧

当前 dev 尚未合入 #7653。`_repo_lock` 块实测仍为 867 行，本单不改 repogit，只登记
`_run_git:reset` 与既有 5 项 waive；#7653 合入后重新统计并收紧 baseline。

## 测试

- `tests/runtime/test_claim_lock_sql_budget.py`：统计 `db_lock` 持有期内游标 execute 次数，
  1/5/20 候选应一致。
- `tests/runtime/test_claim_concurrency.py`：双 claimer 争抢、同会话兄弟竞态、停放期、
  bound fail-closed。
- `tests/runtime/test_issue_7651_lock_heavy_ops.py`：门禁 reset 与逐候选 SQL 正/负样例。