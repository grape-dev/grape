# Issue #4366 — 实现方案（plan）

## 1. 写路径（report_messages）

### 1.1 agent_logs 追加化

- 新函数 `event_store.append_event_agent_logs(event_seq, logs) -> int`：
  - 入参 logs 为 `{"type","data","ts"}` 列表（service 侧构造）。
  - `MAX(idx)+1` 起批量 INSERT 到 `grape_t_event_agent_logs`（`INSERT IGNORE` 防并发重号），
    冲突（唯一键）重试 ≤3（重新取 MAX+1）。
  - 单条 `data` 序列化 >8KB：截断到 8KB 并置 `truncated=1`。
  - 写入后按窗口裁剪：先删 `idx <= max_idx-500`；再按字节从旧到新删至 ≤256KB。
  - 全程只 INSERT/DELETE，**不读 `events.agent_logs`、不 UPDATE 旧列**。
  - 使用 `event_store` 的 runtime 域 db + 域锁；不持 `session_manager.db_lock`。
- `report_messages` 原 `with _edbl:` 段删除，改调用上述函数；失败只告警（与现状一致）。

### 1.2 task_messages 移出全局锁

- 删除 `with db_lock:`（session_manager 全局锁），改为：
  - 单 SQL 原子追加：`INSERT INTO task_messages (...) SELECT ?, COALESCE(MAX(seq),0)+1, ... FROM task_messages WHERE task_id=?`
    （逐条执行，保持批量内 seq 单调）；UNIQUE(task_id, seq) 冲突重试 ≤3 + 指数退避。
  - 使用独立的短事务连接（MySQL 走连接池每 cursor 独立连接；SQLite 单库走一次性连接）；
    提交/回滚语义保留（失败 `_receipt={}`，不返回假成功）。
  - 保留 `seq_start` 预留语义（路由层 peek 的起点），冲突时重新分配。
- 回执 `{"count","seq_start","seq_end"}` 行为不变。

### 1.3 失败语义

- agent_logs 失败：告警，不影响 task_messages 与 fanout（现状）。
- task_messages 失败：回滚、`_receipt={}`（不当作成功范围），保留 #2524 语义。

## 2. 读路径

- 新增 `event_store.get_agent_logs(event_seq, max_bytes=262144, max_rows=500) -> tuple[list, bool]`：
  - 新表倒序取 `max_rows`，正序拼装，按 `max_bytes` 从新到旧裁剪；返回 `(logs, truncated)`。
  - 子表与旧列 `events.agent_logs` **合并**（旧列条目在前，按 `(type, ts, data)` 去重），
    再按上限裁剪；子表非空时旧列的终态标注/升级期早期日志仍可见。
  - 输出元素结构与旧列一致：`{"type","data","ts"}`（`truncated` 条目附带标记）。
- 消费点改造：
  - `routes/events.py::get_event_detail`：`SELECT` 去掉 `agent_logs` 大列，改用 `get_agent_logs`。
  - `routes/issues.py::_attach_event_payloads`：logs 改由新表/回退读取，保留 `logs_truncated`。
  - `engine/transient_retry.py::_collect_tool_uses_from_agent_logs`：改用 `get_agent_logs`。

## 3. 迁移与存量清理

- `src/domains/runtime/migrations/event_agent_logs.py`：
  - `fn`：建主表 + 备份表 + 索引；分批（100 事件/批）读 `events.agent_logs` 非空行 →
    拆条 `INSERT OR IGNORE` 到主表并按上限裁剪 → 写备份 → `UPDATE events SET agent_logs=NULL`。
  - `post_check`：主表存在；且迁移起始水位 `cutoff=MAX(events.seq)` 内
    `SELECT COUNT(*) FROM events WHERE agent_logs IS NOT NULL AND seq<=cutoff` 为 0
    （水位之后的迁移后写入不影响盖章，避免永不收敛）。
  - `rollback_cleanup(conn=None)`：按 `event_seq` keyset 分批（批间释放锁）从备份表
    恢复 `events.agent_logs`；可单测调用。
- `schema_ddl` 同步建表（新装库直接带表）；`_NEW_TABLES` 登记；`register_migration` 版本号
  取未被占用的 `202611250016`（base(weekly-13) 已占用 202611250001..015：012/013 属并行线
  `webhook_rejects_uuid_pk` / `payload_guard_uuid_pk`、015 归 #4374 节点磁盘容量列；撞号会被
  判「已执行」永久跳过。原取 014 与 base 的 tmp-janitor 指标列撞号，PR #2332 QA 复审
  Critical 后改号）。
- `configs/table_ownership.json` 登记 `grape_t_event_agent_logs` / `_backup` 归 runtime。

## 4. db_lock 持有护栏

- `db_lock_metrics.py`：
  - `HOLD_MAX_ENV="DB_LOCK_HOLD_MAX_S"`，`hold_max_s()` 默认 5s（≤0 关闭）。
  - 释放时 `held >= hold_max_s()` → ERROR `db_lock hold max exceeded ... degraded` +
    计数器 `grape_db_lock_hold_max_exceeded_total{owner}`（install 注册）。
  - 记录 `_OVER_BUDGET`（线程 → 是否超限），暴露 `over_hold_budget()` 供幂等追加写降级判断；
    **不 kill、不 rollback**。

## 5. 测试计划

| 用例 | 断言 |
|---|---|
| 追加化 | `report_messages` 后旧列不被 UPDATE；新表有行、idx 连续 |
| 上限 | 600 条 → 保留 ≤500；总字节 ≤256KB；超 8KB 条目 `truncated=1` |
| seq 连续性 | 多线程并发 report_messages → task_messages seq 连续无重复 |
| 读侧 | 大行只返回 ≤256KB/≤500；新表空回退旧列 |
| 迁移回滚 | 清理后旧列 NULL；`rollback_cleanup` 恢复原值 |
| 护栏 | 持锁超 `DB_LOCK_HOLD_MAX_S` → ERROR + 计数 + `over_hold_budget()` True |

## 备份表保留窗口（A7 复审，PR #2332）

主表 `grape_t_event_agent_logs` 按事件窗口有界（`MAX_ROWS=500` / `MAX_BYTES=262144`），
备份表 `grape_t_event_agent_logs_backup` 原先只写不裁 → 随 `events` 行数单调增长。

| 项 | 取值 | 依据 |
|---|---|---|
| 保留窗口 | `BACKUP_KEEP_EVENTS = 2000`（env `GRAPE_EVENT_AGENT_LOGS_BACKUP_KEEP_EVENTS`） | 与 events 日均写入同量级，够覆盖「事故当天回查原文」；单条 ≤8KB → 2000 条 ≈16MB |
| 裁剪时机 | 迁移每批搬行后 `_trim_backup()`；另有 `trim_backup_window()` 供 sweeper/运维单独调用 | 按 `event_seq` 取最近 N 个，幂等、可重跑 |
| 未实测 | `<undecided: events 日增量与备份表实际占用实测>` | — |
