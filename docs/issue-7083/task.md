# Task: Issue #7083 — PR 审查去重账本索引化

- [x] 新增迁移：`grape_t_pr_review_dedupe_keys` 表（主键 `(repo_key, dedupe_hash, event_seq)`）+ 时间窗/清理索引
- [x] 迁移：`events(repo_key, issue_id, agent_type, status)` 复合索引 + `events(created_at)` 回填索引
- [x] 迁移：近 600s 窗口存量 payload 键按事件粒度回填
- [x] `event_store`：事件落库同事务按事件粒度登记去重键；窗口外周期回收
- [x] `event_pipeline`：查询改独立表等值 + 时间窗，返回同键全部行（任一 hit 阻断）；主路由直插同事务登记
- [x] `webhook`：status issue 维度保持全量；`_active_a2a_event_seqs` 返回全部活跃 seq（不截断）
- [x] 回归 `tests/runtime/test_issue_4385_pr_review_dedupe.py`
- [x] 新增守卫测试：主键含 event_seq、查询无 LIKE；同键多事件任一活跃即阻断、最新 completed 复用