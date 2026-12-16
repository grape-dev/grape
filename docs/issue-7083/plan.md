# Plan: Issue #7083 — PR 审查去重账本索引化

## 设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 写入落点 | `_insert_event_row` 内、与事件行同一事务 | 唯一能拿到事件 seq 的收口点；下游查询 JOIN events 读 status |
| 账本粒度 | 主键 `(repo_key, dedupe_hash, event_seq)` | 多场景 fan-out 事件继承同一批键；只留最新一行会丢掉较早 running 事件而重复派发，事件粒度才与旧「同键任一活跃即阻断」等价 |
| 键入主键 | `dedupe_hash` = 键 SHA-256 | MySQL 复合主键会把 TEXT 收成 `VARCHAR(191)`，长键截断后查询永不命中；定长哈希规避 |
| 幂等 | `ON CONFLICT(repo_key, dedupe_hash, event_seq) DO UPDATE` | 同一 (键, 事件) 重入幂等，不跨事件覆盖 |
| 存量回填 | 迁移内一次性回填近 600s 窗口 | 窗口外历史键永不被查询命中；无需全量回填 |
| 查询 | 新表 `(repo_key, dedupe_hash)` 等值 + `created_at >= cutoff`，返回同键全部行，LEFT JOIN events | 去掉 LIKE 与逐行 JSON；status 现读保留活跃/终态语义，任一 hit 阻断 |
| 窗口外回收 | `events(created_at)` 索引 + 周期 `purge_stale_pr_review_dedupe_keys` | 回填范围扫描不全表扫描；账本随 PR 推送增长，需 TTL 回收 |
| 落地方式 | `register_migration(kind="safe", domains=("runtime",))` | 存量库启动不跑 `_create_tables`，必须迁移建表建索引（#4385 判例） |

## 改动

- 新增 `src/domains/runtime/migrations/ensure_pr_review_dedupe_keys_table.py`：
  建表（主键含 event_seq + dedupe_hash）、`(repo_key, dedupe_hash, created_at)` 与
  `(created_at)` 索引、events 复合/created_at 索引、近窗口回填、`post_check`。
- `src/api/db_setup.py`：全新库 `_create_indexes` 同步补 events 索引。
- `src/domains/runtime/event_store.py`：`_register_pr_review_dedupe_keys` 事件粒度登记；
  `purge_stale_pr_review_dedupe_keys` 窗口外回收。
- `src/domains/runtime/pipeline/event_pipeline.py`：查询按键哈希返回同键全部行；
  删除 LIKE 转义与 payload 解析。
- `src/domains/runtime/routes/webhook.py`：status issue 维度保持全量；
  `_active_a2a_event_seqs` 返回全部活跃 seq（靠复合索引收敛，不截断）。
- `src/api/server_tasks.py`：周期任务调用账本清理。

## 取舍

- 不做回填期双读：回填已覆盖窗口内全部存量键，旧 payload 只保留历史，不再被读。
- 账本写失败 fail-open（不阻断事件落库），与去重「不得阻断派发」口径一致。
- `events(created_at)` 索引为回填一次性构建，代价集中在升级首次启动。