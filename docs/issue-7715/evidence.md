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
- 未命中逐列探测（含 DB schema 代次读取）：p50 0.633ms / p95 0.939ms；
- 进程级缓存命中（每次仍读一次轻量 DB schema 代次）：p50 0.465ms / p95 0.617ms，
  不再执行 `PRAGMA table_info` / `information_schema.columns`。
- 跨进程失效：SQLite 由 `PRAGMA schema_version`、MySQL 由 `meta.schema_epoch`
  （DDL 入口 `bump_schema_epoch` 更新）进入缓存键；另一连接提交 ADD/DROP 列后，
  读连接下一次探测自动收敛，无需本地失效或重启。
- 新增测试覆盖：缓存命中、跨连接/跨进程 ADD+DROP DDL 自动收敛、显式失效后新列立即可见、
  探测失败不缓存、迁移后新列立即可见、`pr_number` 数字/限长归一与超长回填留空。

## 3. EXPLAIN 索引命中

SQLite `EXPLAIN QUERY PLAN`（结构化第一分支）：
`SEARCH events USING INDEX idx_events_repo_pr_seq (repo_key=? AND pr_number=? AND seq>?)`；
`UNION ALL` 回退分支仅扫描 `pr_number=''` 的存量行，Python 侧仍按 PR 号精确复核。

## 4. 回归

- `tests/runtime/test_issue_7715_read_path_ledger.py`（8 passed：含缓存/跨连接 DDL/
  pr_number 归一/迁移回滚/explain/回退/无锁读/并发读写/零重复探测）+
  `tests/scripts/test_check_read_path_lock.py`（3 passed：门禁正反例 + 仓库基线）：
  11 passed。
- `check_read_path_lock.py`、`check-arch.py`、`check_lock_heavy_ops.py`、
  `check_pipeline_contract.py` 通过。
- `test_issue_6909/6675/6749/6939/5202/5132` 等既有 QA/PR 账本测试：58 passed，
  2 个失败在基线 `def74b203` 同样复现（环境缺少 `pr` skill 生成 runtime_blocked
  事件覆盖最新 qa 事件，与本次改动无关）。
- `check_lock_heavy_ops.py`、`check_pipeline_contract.py`、`check_async_blocking.py`、
  `check_read_path_lock.py` 均通过。
