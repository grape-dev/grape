# Issue #5400 — 任务拆解（task）

| # | 任务 | 状态 |
|---|---|---|
| 1 | 新增 `engine/sandbox_queue.py`（退避梯度/列探测/claim 过滤片段/throttle 记账/唤醒/长排队告警/attempt） | done |
| 2 | `agent_tasks` 三列：schema_ddl + 迁移 202612020003 + db_setup 字面量登记 | done |
| 3 | `requeue_task(queue_wait=...)`：保留 `created_at`、排队标记、连续 throttle 记账 | done |
| 4 | `claim()/claim_by_tag` 候选 SQL 停放过滤（4 处）+ 容量闸长排队打点 | done |
| 5 | `update_task_status` 终态释放槽位 → 唤醒最早排队 | done |
| 6 | cloud_worker 回队带 `queue_wait`；precheck 指标带 `attempt` | done |
| 7 | client/route 透传 `queue_wait` | done |
| 8 | Prometheus 计数器 + seed 告警规则 + `deploy/alerts.yml` | done |
| 9 | 回归用例 `tests/runtime/test_issue_5400_sandbox_queue_loop.py`（16 例） | done |
| 10 | 既有用例回归：`tests/runtime` 全量 + 迁移门禁 + `make lint` + `check-arch.py` | done |