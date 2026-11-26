# Issue #4366 — report_messages 全局锁内 agent_logs 整列重写治理（实现规格）

> 基线：`arch-weekly-11-ljt`｜上游 Spec：Issue #4366 评论 id=203711607（issue agent）
> 本文件是 **coding 侧落地规格**：把上游 Spec 的「要什么」收敛成「代码怎么改、验收怎么测」。

## 1. 背景与目标

生产 2026-11-25 13:52–13:54 四台主控同时持有进程级 `db_lock` 78–121s：`events.agent_logs`
单行最大 852,523 字符（≈833KB），`report_messages` 在 `with _edbl:`（`session_manager.db_lock`）
内对它做「SELECT 全量 → `_prev + _logs` → UPDATE 整列」；同函数 `task_messages` 的
`SELECT MAX(seq)` + N 条 INSERT 也在同一把全局锁内。两端叠加 → InnoDB 行锁排队 →
进程级锁长持有 → claim/heartbeat/tags 全排队（252 slow wait / 819 次 499 / 212 次 502）。

目标（与上游 Spec 对齐）：

1. `events.agent_logs` 写入 **append-only**，不再读全量/整列重写；单条 data >8KB 截断。
2. `agent_logs` 硬上限：**≤256KB 且 ≤500 条**（先到为准），超出以 `truncated` 标注。
3. `task_messages` 原子追加（UNIQUE + MAX+1 + 冲突重试 ≤3），**移出全局 `db_lock`**。
4. 读侧 `get_agent_logs` 带上限投影 + 新表空时回退旧列（灰度双读）。
5. `DB_LOCK_HOLD_MAX_S`（默认 5s）只告警 + 降级标记，不 kill 请求。
6. 存量 >100KB 大行一次性清理（可回滚快照）。

## 2. 范围

### In Scope

- `src/domains/runtime/engine/service.py::report_messages`
- `src/domains/runtime/event_store.py`（新增 `append_event_agent_logs` / `get_agent_logs`）
- `src/domains/runtime/schema_ddl.py`、`src/api/db_setup.py`、`src/domains/runtime/migrations/`
- `src/domains/runtime/routes/events.py`、`src/domains/runtime/routes/issues.py`、
  `src/domains/runtime/engine/transient_retry.py`（读侧消费点）
- `src/kernel/db_lock_metrics.py`（持有上限护栏）
- `configs/table_ownership.json`（新表归属 runtime）
- `tests/runtime/` 新增/修订用例

### Out of Scope

- 网关/worker 重启窗 502（#3969）
- 全局 `db_lock` 整体移除与其余锁内重路径（#3688）
- MySQL `innodb_lock_wait_timeout` 参数调优（sre 部署侧）

## 3. 关键设计决策

| 决策 | 选择 | 理由 |
|---|---|---|
| 落地形态 | `grape_t_event_agent_logs(event_seq, idx, type, ts, data, truncated)`，PK(event_seq, idx) | 子表天然规避 MEDIUMTEXT 整行重写；A6 规则要求新表 `grape_t_` 前缀 |
| 写入方式 | 只 INSERT（`MAX(idx)+1` 起批量），UNIQUE/1062/1213/1205 冲突退避重试 ≤3 | 无读-改-写；旧列不再被 report_messages UPDATE；多主死锁/等锁超时不丢整批 |
| 上限口径 | 行数 500 与字节 256KB **先到为准** | 条数防高频碎日志，字节防单条巨型 |
| 单条上限 | data 序列化 >8KB → 截断 + `truncated=1` | 防单条巨型撑爆窗口 |
| 读侧 | 倒序取 limit 再正序拼装；子表 + 旧列合并去重 | direct 路径（只写旧列）的终态标注与早期日志不丢 |
| 锁 | 写路径用 runtime 域锁（`event_store.db_lock`）或不持锁短事务，**不持 `session_manager.db_lock`** | 与 #3927 口径统一；域锁与进程全局锁是两把 |
| 持有护栏 | `DB_LOCK_HOLD_MAX_S` 超限 ERROR + 计数 + 降级标记，不 kill | 强 rollback 会丢 messages 回报形成数据缺口 |
| 存量清理 | 分批 `INSERT OR IGNORE` 拆条 → 旧列置 NULL → 备份表留快照；post_check 以起始 max(seq) 为水位 | 在线可回滚，不持全局锁，不因迁移后写入永不收敛 |

## 4. 数据模型

```sql
CREATE TABLE IF NOT EXISTS grape_t_event_agent_logs (
    event_seq  BIGINT      NOT NULL,
    idx        INTEGER     NOT NULL,
    type       VARCHAR(64) NOT NULL DEFAULT 'log',
    ts         VARCHAR(64) DEFAULT '',
    data       MEDIUMTEXT,
    truncated  TINYINT     NOT NULL DEFAULT 0,
    PRIMARY KEY (event_seq, idx)
)
```

- `idx`：事件内单调序号（1 起），用于上限窗口与稳定排序。
- `data`：JSON 序列化后的原始 data（dict/list 保结构），超 8KB 截断。
- `truncated`：该条是否被截断（读侧透出）。

备份表（迁移创建，供回滚）：

```sql
CREATE TABLE IF NOT EXISTS grape_t_event_agent_logs_backup (
    event_seq  BIGINT NOT NULL,
    agent_logs MEDIUMTEXT,
    created_at VARCHAR(64) DEFAULT '',
    PRIMARY KEY (event_seq)
)
```

## 5. 验收标准（可测）

- [ ] `report_messages` 源码内不再出现 `UPDATE events SET agent_logs=`；833KB 旧行存在时单批写入不读该行。
- [ ] 读侧单次 ≤256KB 且 ≤500 条；超限 `truncated=true`。
- [ ] `task_messages` 写入不持 `session_manager.db_lock`；并发下 seq 连续、无丢、无重。
- [ ] 存量清理后 `MAX(LENGTH(agent_logs))` 对已迁移行为 0（NULL）；回滚函数可恢复。
- [ ] `DB_LOCK_HOLD_MAX_S` 超限产生 ERROR + 计数 + `over_hold_budget()` 标记，覆盖单测。
- [ ] 现有测试全绿 + 新增用例覆盖追加/上限/seq/双读/迁移回滚/护栏。