# Spec: Issue #7083 — PR 审查去重账本索引化

## 目标

把 PR 审查去重账本从 `events.payload._pr_review_dedupe_keys` + `payload LIKE`
前导通配扫描 + 逐行 `json.loads`，迁为独立表 `grape_t_pr_review_dedupe_keys`
（`(repo_key, dedupe_key)` 唯一 + 时间窗索引，等值查询）；同时为 A2A 活跃事件
查询补有界上限，并建 `events(repo_key, issue_id, agent_type, status)` 复合索引。
`_pr_review_dedupe_key` 生成逻辑不变，命中 / 未命中 / 时间窗三态与旧实现等价。

## 范围

- 改动：`event_pipeline._query_pr_review_dedupe_rows` 与主路由直插登记、`event_store`
  事件落库登记、新迁移（建表 + 索引 + 近窗口回填）、`webhook` 活跃事件查询护栏。
- 不动：`events.payload` 存量结构、锁模型、`/api/a2a/status` Issue 维度全量契约；
  不自行合入 PR。

## 验收

1. 判重查询无 `payload LIKE`、无逐行 payload 解析；新表按 `(repo_key, dedupe_key)` 等值命中。
2. 新表唯一约束存在；同键重复写入幂等（一行，且以最新登记事件为准）。
3. 命中 / 未命中 / 时间窗边界与旧实现等价；`tests/runtime/test_issue_4385_pr_review_dedupe.py` 回归。
4. `append_event` 与主路由直插两条写入路径都登记账本，等值查询可命中。
5. `/api/a2a/status` Issue 维度保持全量（与开放文档一致）；`_active_a2a_event_seqs` 有界且取最新；复合索引建成。
