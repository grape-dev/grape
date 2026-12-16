# Spec: Issue #7083 — PR 审查去重账本索引化

## 目标

把 PR 审查去重账本从 `events.payload._pr_review_dedupe_keys` + `payload LIKE`
前导通配扫描 + 逐行 `json.loads`，迁为独立表 `grape_t_pr_review_dedupe_keys`
（`(repo_key, dedupe_key)` 唯一 + 时间窗索引，等值查询）；同时为 A2A 去重 /
status 查询补 LIMIT 与 `events(repo_key, issue_id, agent_type, status)` 复合索引。
`_pr_review_dedupe_key` 生成逻辑不变，命中 / 未命中 / 时间窗三态与旧实现等价。

## 范围

- 改动：`event_pipeline._query_pr_review_dedupe_rows`、`event_store` 事件落库登记、
  新迁移（建表 + 索引 + 近窗口回填）、`webhook` 两个查询护栏。
- 不动：`events.payload` 存量结构、`run_pipeline`、锁模型；不自行合入 PR。

## 验收

1. 判重查询无 `payload LIKE`、无逐行 payload 解析；新表按 `(repo_key, dedupe_key)` 等值命中。
2. 新表唯一约束存在；同键重复写入幂等（一行，且以最新登记事件为准）。
3. 命中 / 未命中 / 时间窗边界与旧实现等价；`tests/runtime/test_issue_4385_pr_review_dedupe.py` 回归。
4. status issue 维度查询与 `_active_a2a_event_seqs` 有界；复合索引建成。