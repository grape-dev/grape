# Issue #7715 方案设计

## 1. schema 探测进程级缓存
- `column_exists(cursor, table, column)` 键：`(连接作用域, 进程DDL代次, DB schema 代次, table, column)`，
  连接作用域取 SQLite 路径或 MySQL DSN 摘要 + 域连接池代次（不随工作线程变化）；
  探测失败不缓存。
- 跨进程失效：SQLite 读 `PRAGMA schema_version`（其他连接/进程提交 DDL 即变化）；
  MySQL 读共享 `meta.schema_epoch`，由 `bump_schema_epoch()` 在 DDL 入口更新。
  `012` 脚本 apply/rollback 在独立进程提交 DDL 后同样更新该代次，运行中读进程无需重启即收敛。
- 本地失效触发点：
  - `src/api/db_setup.py::_ensure_column`（所有幂等补列）；
  - `src/api/db_setup.py::_run_migrations_with_conn`（每条注册迁移执行后）；
  - `src/api/db_setup.py::_run_all_migrations`（老轨结束）；
  - 迁移模块自身直接 DDL（`events_pr_number_column.py` 补列/建索引/回滚）；
  - 测试/运维手工 ALTER 显式调用 `invalidate_schema_cache()`。
- 两个 QA 账本查询（`find_latest_qa_event_by_pr`、`find_qa_events_after_seq_by_pr`）
  的列探测全部命中缓存，热路径不再执行 `PRAGMA table_info` / `information_schema.columns`。

## 2. QA/PR 账本结构化索引
- `events` 新增影子列 `pr_number VARCHAR(32) DEFAULT ''`，应用写入/合并 payload 时
  由 `event_pr_number_from_payload` 提取；仅接受去除 `#`/空白后的 ASCII 数字且长度
  不超过列宽（32），非法/超长值落空串并保留读侧 `payload LIKE` 回退，避免 MySQL 严格
  模式 1406 与 SQLite 忽略长度的双后端分歧。存量行由迁移回填。
- 回填批大小 1000 与仓库标准分批执行器 `db_setup._backfill_in_batches` 默认值对齐
  （kind=backfill 契约：每批独立提交、幂等续跑）；迁移登记 kind=`backfill`。
- 索引 `idx_events_repo_pr_seq(repo_key, pr_number, seq)`。
- QA/coding PR 查询优先 `pr_number=?`，并用 `UNION ALL` 保留 `pr_number='' AND payload LIKE ?`
  回退分支；列缺失时退化为纯 LIKE；Python 侧保持精确复核与 LIMIT 兜底。
- 迁移：`src/domains/runtime/migrations/events_pr_number_column.py`（版本 202612220002，
  幂等补列/建索引/回填，`rollback_events_pr_number` 删索引与列）；
  独立脚本 `scripts/migrations/012_events_pr_number_ledger.py` 支持 dry-run/apply/rollback。
  迁移函数与独立脚本均不获取进程级 `db_lock`（MySQL 独立脚本用命名锁串行化）。
- 回滚可见性：回滚删除列/索引后在 MySQL 更新 `meta.schema_epoch`、SQLite 由
  `PRAGMA schema_version` 感知；所有在线进程下一次列探测即回退 LIKE，不依赖重启。

## 3. 读路径迁移清单
- `event_store.py`：`find_event_by_seq`、`read_event_failure`、`find_accepted_a2a_repo_key`、
  `find_recent_same_event`、`get_event_guard_holder`、`find_recent_duplicate_comment`、
  `resolve_event_type_for_seq`、`get_events`、`get_event_count`、`get_events_grouped_by_issue`、
  `find_latest_qa_event_by_pr`、`find_qa_events_after_seq_by_pr`、`find_completed_qa_events_by_pr`、
  `find_coding_dispatch_for_qa_verdict`、`find_active_coding_event_by_pr`。
- `routes/events.py`：事件详情主查询/task_id 回退/队列时间线/skill 名/前后导航/引擎归因/
  任务信息/runtime 名、`_load_event`、`_list_thread`、列表 count+列表查询、审计目标回查、
  自循环跳过回查、trace origin 装配。
- `routes/issues.py`：PR 订阅事件存在性/标题读路径。
- 未迁移（保留 db_lock，写入/事务语义需要）：`find_event_by_idempotency_key`（事务内
  与未提交写入同连接读取）、`find_terminal_event_replay`（与前述同一锁内双查）、
  其他存量读路径已由棘轮 baseline 登记，本单不扩大范围。

## 4. 门禁
- `scripts/check_read_path_lock.py`：禁 runtime 域纯读函数新增/扩大 `with db_lock`
  （存量登记 `configs/read_path_lock_baseline.json`）；禁同函数重复探测同列；接入 `make lint`。
- `check_lock_heavy_ops.py`、`check_pipeline_contract.py` 保持不回归。

## 5. 大表容量与分区/归档延期说明
- `events` 无归档持续增长沿用 `docs/issue-542/spec.md` 的既有结论（归档/保留期拆后续任务）。
  本单只新增定长影子列与 `(repo_key, pr_number, seq)` 复合索引，未新增表或 JSON 存储。
- 回填按批提交（`_BACKFILL_BATCH_SIZE`）避免长事务/长 MDL；触发归档/分区专项评估的
  阈值：启动回填窗口超过 `db_setup._migrate_lock_timeout()`，或生产实测 events 行数
  达到容量上限时启动。容量上限与保留期依赖生产增长率/业务要求，登记在
  `docs/issue-7715/pending-values.md`（`events_partition_trigger_rows` /
  `events_archive_retention_days`），本单不臆造数值。

## 6. 验收与度量
- 新增 `tests/runtime/test_issue_7715_read_path_ledger.py`、
  `tests/scripts/test_check_read_path_lock.py`；说明见 `docs/issue-7715/evidence.md`。
