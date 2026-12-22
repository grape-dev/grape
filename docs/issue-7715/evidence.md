# Issue #7715 回归与度量证据

环境：本地 SQLite，合成 `events` 4000 行（其中目标 PR 匹配 200 行），
目标查询 `find_completed_qa_events_by_pr(repo, pr, limit=200)`。

## 1. 锁持有与竞争下延迟对比

| 路径 | 锁持有 | 并发写者持锁 10ms 时 p50 | p95 |
|---|---|---|---|
| 旧路径：`with db_lock` + `payload LIKE` + 未缓存 schema 探测 | ~2.1 ms/次 | 10.23 ms | 10.30 ms |
| 新路径：`runtime_read` 免锁 + `pr_number` 索引 + 缓存探测 | 0 ms | 0.23 ms | 0.27 ms |

复现方式：写入 4000 行合成事件（每 20 行命中目标 PR），后台线程循环
`with db_lock: sleep(0.01)` 制造竞争，分别计时 60 次旧 LIKE 查询与新结构化查询，
取 p50/p95。旧路径单次持锁 p50≈2.10ms / p95≈2.19ms（无竞争微基准）。

## 2. schema 探测缓存

同一 5 列探测（`structured_output/exit_code/duration/failure_info/pr_number`）：
- 每次失效后重新探测：p50 0.76ms / p95 0.81ms（每列一条 PRAGMA）；
- 进程级缓存命中：p50 0.35ms / p95 0.39ms，热路径 0 次 schema SQL。
- 新增测试覆盖：缓存命中、`ALTER` 后未失效仍命中、显式失效后新列立即可见、
  探测失败不缓存、迁移后新列立即可见。

## 3. EXPLAIN 索引命中

SQLite `EXPLAIN QUERY PLAN`（结构化第一分支）：
`SEARCH events USING INDEX idx_events_repo_pr_seq (repo_key=? AND pr_number=? AND seq>?)`；
`UNION ALL` 回退分支仅扫描 `pr_number=''` 的存量行，Python 侧仍按 PR 号精确复核。

## 4. 回归

- `tests/runtime/test_issue_7715_read_path_ledger.py`：10 passed（含缓存/迁移回滚/
  explain/回退/无锁读/并发读写/门禁）。
- `tests/scripts/test_check_read_path_lock.py`：门禁正反例 + 仓库基线通过。
- `test_issue_6909/6675/6749/6939/5202/5132` 等既有 QA/PR 账本测试：58 passed，
  2 个失败在基线 `def74b203` 同样复现（环境缺少 `pr` skill 生成 runtime_blocked
  事件覆盖最新 qa 事件，与本次改动无关）。
- `check_lock_heavy_ops.py`、`check_pipeline_contract.py`、`check_async_blocking.py`、
  `check_read_path_lock.py` 均通过。
