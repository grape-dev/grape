# Plan: Issue #7083 — PR 审查去重账本索引化

## 设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 写入落点 | `_insert_event_row` 内、与事件行同一事务 | 唯一能拿到事件 seq 的收口点；下游查询 JOIN events 读 status |
| 幂等 | `INSERT ... ON CONFLICT(repo_key, dedupe_key) DO UPDATE` | 同键只留一行，且覆盖为最新登记事件（对齐旧 `ORDER BY seq DESC` 取最新行） |
| 存量回填 | 迁移内一次性回填近 600s 窗口 | 窗口外历史键永不被查询命中；无需全量回填 |
| 查询 | 新表等值 + `created_at >= cutoff`，LEFT JOIN events | 去掉 LIKE 与逐行 JSON；status 现读保留活跃/终态语义 |
| 落地方式 | `register_migration(kind="safe", domains=("runtime",))` | 存量库启动不跑 `_create_tables`，必须迁移建表建索引（#4385 判例） |

## 改动

- 新增 `src/domains/runtime/migrations/ensure_pr_review_dedupe_keys_table.py`：
  建表、`(repo_key, created_at)` 索引、events 复合索引、近窗口回填、`post_check`。
- `src/api/db_setup.py`：注册迁移；全新库 `_create_indexes` 同步补复合索引。
- `src/domains/runtime/event_store.py`：`_register_pr_review_dedupe_keys`，事件落库同事务登记。
- `src/domains/runtime/pipeline/event_pipeline.py`：重写查询；删除 LIKE 转义与 payload 解析。
- `src/domains/runtime/routes/webhook.py`：status issue 维度与 `_active_a2a_event_seqs` 补 LIMIT。

## 取舍

- 不做回填期双读：回填已覆盖窗口内全部存量键，旧 payload 只保留历史，不再被读。
- 账本写失败 fail-open（不阻断事件落库），与去重「不得阻断派发」口径一致。
