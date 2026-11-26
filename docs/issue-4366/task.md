# Issue #4366 — 任务拆解

| # | 任务 | 产物 | 验收 |
|---|---|---|---|
| T1 | 新表 DDL + 归属登记 + 建表迁移 | `schema_ddl._EVENT_AGENT_LOGS_DDL`、`db_setup._NEW_TABLES`、`configs/table_ownership.json` | `PRAGMA table_info` 有 6 列、PK(event_seq,idx) |
| T2 | 写侧追加函数 | `event_store.append_event_agent_logs` | 只 INSERT/DELETE；8KB 截断；500 条/256KB 窗口 |
| T3 | `report_messages` 改造 | service.py | 无 `UPDATE events SET agent_logs=`；无全局锁包 messages |
| T4 | `task_messages` 原子追加 | service.py `_append_task_messages` | UNIQUE+MAX+1+重试 3；回滚语义保留 |
| T5 | 读侧 `get_agent_logs` | event_store.py | 上限投影 + 双读回退 |
| T6 | 读消费点接入 | events.py / issues.py / transient_retry.py | 不再整列读 agent_logs |
| T7 | 存量清理迁移 + 回滚 | migrations/event_agent_logs.py | `MAX(LENGTH(agent_logs))=0`；rollback 可恢复 |
| T8 | db_lock 护栏 | db_lock_metrics.py | 超限 ERROR+计数+`over_hold_budget()` |
| T9 | 回归与新增测试 | tests/runtime/test_issue_4366_* | 新增用例全绿；现有测试全绿 |
| T10 | PR + Issue 评论 + A2A QA | PR、A2A seq | 流水线可继续 |