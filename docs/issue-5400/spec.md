# Issue #5400 —（实现说明）沙箱容量预检排队「回池 + 退避 + 唤醒」闭环

## 1. 需求（来源：Issue #5400 Spec 评论 206599828）

容量预检（`active >= max_sandboxes`）落地的任务回池后没有退避与唤醒：worker 以 ≈3.7s
节奏反复 `claim → throttle → requeue`（现场 46 次空转），`requeue(force=True)` 又反复
把 `created_at` 推到队尾 → 后建任务插队获批；任务静默 100 分钟无人再认领。

## 2. 实现

| 行为 | 实现 |
|---|---|
| 连续 throttle ≥3 回池停放 | `engine/sandbox_queue.record_capacity_throttle()` 记 `queue_throttle_streak`；≥3 次置 `queue_parked_until = now + 退避`（默认 60/300/900s 梯度，env `GRAPE_SANDBOX_QUEUE_PARK_BACKOFFS`）；领候选枚举按该列在 SQL 阶段过滤（`claim()/claim_by_tag` 四条候选 SQL 共用 `claim_park_filter`） |
| 排队回池保留 FIFO 序 | `service.requeue_task(..., queue_wait=...)` 不改写 `created_at`（900s 硬窗口基线改由既有 `serial_wait_since` 刷新）；真实 force-requeue 仍推队尾 |
| 槽位释放唤醒 | `update_task_status` 终态释放槽位处调 `sandbox_queue.wake_earliest_queued()`：按 `created_at` 唤醒最早停放任务（清停放/清零计数），下次认领轮询（秒级）即可拿到 → ≤60s |
| 长排队可观测 | `sandbox_queue.note_queued_long()`：排队 > `GRAPE_SANDBOX_QUEUED_LONG_S`（默认 900s）产出 `sandbox_setup_queued_long` 指标行 + WARNING + Prometheus `grape_sandbox_setup_queued_long_total` + `deploy/alerts.yml` `GrapeSandboxSetupQueuedLong`；按 `queue_long_alerted_at` 幂等，只告警不判死 |
| `RECENT_FORCE_REQUEUE` 收紧 | 排队回池写 `RECENT_QUEUE_REQUEUE`（含 reason）；`recently_force_requeued()` 识别两个 code，auto-fix 守卫窗口不再依赖 FORCE 标记 |
| precheck_queued 指标去重 | 指标行带 `attempt=<第几次排队尝试>`（服务端连续 throttle 计数经 `errors` 的 `SANDBOX_QUEUE_STATE` 条目下发）；`1 任务被拒 46 次` 与 `46 任务各拒 1 次` 可区分 |

## 3. 兼容/降级

- 新列由注册式迁移 `202612020003`（`runtime/migrations/sandbox_queue_state_columns.py`）补齐；
  `schema_ddl._AGENT_TASKS_DDL` 新装库直接带列。
- 旧库/精简测试 schema 缺列：`sandbox_queue` 全部 SQL 片段与写点退化为 no-op
  （`queue_columns()` 探测），认领/回队主路径行为不变。

## 4. 验收对照

- [x] 连续 throttle ≥3 → 停放，停放期内反复 claim 均为 None（`tests/runtime/test_issue_5400_sandbox_queue_loop.py`）
- [x] 槽位释放按 `created_at` 唤醒最早任务，后建任务不被优先
- [x] >900s 指标 1 条/轮次、任务仍在池中（不判死）
- [x] 排队回池不写 `RECENT_FORCE_REQUEUE`；真实 force-requeue 仍写
- [x] precheck_queued 指标带 attempt 维度