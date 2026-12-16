# Task: Issue #7083 — PR 审查去重账本索引化

- [x] 新增迁移：`grape_t_pr_review_dedupe_keys` 表 + 唯一键 + 时间窗索引
- [x] 迁移：`events(repo_key, issue_id, agent_type, status)` 复合索引
- [x] 迁移：近 600s 窗口存量 payload 键回填
- [x] `event_store`：事件落库同事务登记去重键（幂等 upsert）
- [x] `event_pipeline`：查询改独立表等值 + 时间窗，删除 LIKE / 逐行 JSON；主路由直插同事务登记
- [x] `webhook`：status issue 维度保持全量；`_active_a2a_event_seqs` 有界且取最新
- [x] 回归 `tests/runtime/test_issue_4385_pr_review_dedupe.py`
- [x] 新增守卫测试：唯一索引存在、查询无 LIKE；登记幂等 + 最新事件命中
