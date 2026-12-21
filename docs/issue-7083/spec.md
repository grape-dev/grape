# Spec: Issue #7083 — PR 审查去重账本索引化

## 目标

把 PR 审查去重账本从 `events.payload._pr_review_dedupe_keys` + `payload LIKE`
前导通配扫描 + 逐行 `json.loads`，迁为独立表 `grape_t_pr_review_dedupe_keys`
（`(repo_key, dedupe_hash, event_seq)` 主键 + 时间窗索引，等值查询）；同时为
A2A 活跃事件查询补 `events(repo_key, issue_id, agent_type, status)` 复合索引、
为账本回填补 `events(created_at)` 索引。`_pr_review_dedupe_key` 生成逻辑不变，
命中 / 未命中 / 时间窗三态与旧实现等价。

账本保留**事件粒度**：同一去重键被多个 fan-out 事件登记时每个事件各一行，查询
返回窗口内同键全部行，恢复旧实现「任一事件活跃/已完成即阻断」。键以 SHA-256
入主键（`dedupe_hash`），规避 MySQL 侧 TEXT 主键被收成 `VARCHAR(191)` 的截断。

## 范围

- 改动：`event_pipeline._query_pr_review_dedupe_rows` 与主路由直插登记、`event_store`
  事件落库登记与窗口外清理、新迁移（建表 + 索引 + 近窗口回填）、`webhook` 活跃事件
  查询补全。
- 不动：`events.payload` 存量结构、锁模型、`/api/a2a/status` Issue 维度全量契约；
  不自行合入 PR。

## 验收

1. 判重查询无 `payload LIKE`、无逐行 payload 解析；新表按 `(repo_key, dedupe_hash)`
   等值 + 时间窗命中。
2. 新表主键为 `(repo_key, dedupe_hash, event_seq)`；同键多事件各留一行，同一
   `(键, 事件)` 重复写入幂等。
3. 命中 / 未命中 / 时间窗边界与旧实现等价：同键任一行活跃/已完成即阻断，不被较新
   的 failed 行覆盖而重复派发；`tests/runtime/test_issue_4385_pr_review_dedupe.py` 回归。
4. `append_event` 与主路由直插两条写入路径都登记账本，等值查询可命中。
5. `/api/a2a/status` Issue 维度保持全量（与开放文档一致）；`_active_a2a_event_seqs`
   返回全部活跃 seq（不截断，否则丢掉较早 running 会重复派发），复合索引建成。
6. 账本窗口外行由周期任务回收，不随 PR 推送无界累积。