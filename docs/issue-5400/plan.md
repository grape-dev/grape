# Issue #5400 — 方案设计（plan）

## 1. 决策

| 决策 | 选项 | 选择 | 理由 |
|---|---|---|---|
| 退避实现 | 线程内 sleep / 回池 + 停放时间戳 | 回池 + `queue_parked_until` 列 | 不占认领线程；候选枚举在 SQL 阶段过滤，停放任务不占候选窗口名额（否则队首停放任务会挡住后续可认领任务） |
| 停放上限 | 无限停放 / 梯度封顶 | 梯度封顶（60/300/900s） | 唤醒器之外的第二道保险：无人唤醒也不会永久沉寂（Spec §6 风险缓解） |
| 排队序来源 | claim 到达顺序 / `created_at` | `created_at`（排队回池不改写） | 消除后建任务插队；900s 判死窗口改用既有 `serial_wait_since` |
| 长排队形态 | 直接判 failed / 仅告警 | 仅告警 | 与 #4814「容量不足不判 failed」口径一致 |
| 指标维度 | 按尝试 / 按 task 去重 | task 幂等 + attempt 标签 | 面板数值不因去重归零，又能下钻尝试次数 |
| 标记语义 | 复用 `RECENT_FORCE_REQUEUE` / 新 code | 新 `RECENT_QUEUE_REQUEUE` | 正常排队不该被标成 force-requeue；守卫读取两个 code，窗口语义不变 |

## 2. 改动面

- 新增 `src/domains/runtime/engine/sandbox_queue.py`（纯函数 + 列探测 + 退避/唤醒/长排队打点）。
- `service.py`：`requeue_task(queue_wait=...)`、`_mark_requeue_guard(code/reason)`、
  `recently_force_requeued` 双 code、`claim()/claim_by_tag` 候选 SQL 停放过滤、
  `_claim_capacity_gate` 闸侧长排队打点、`update_task_status` 终态唤醒。
- `cloud_worker.py`：预检回队带 `queue_wait`；指标线带 `attempt`。
- `client.py` / `routes/runtime.py`：`requeue` 透传 `queue_wait`。
- `schema_ddl.py` + `migrations/sandbox_queue_state_columns.py` + `db_setup.py`（202612020003）。
- `kernel/sandbox_status_metrics.py`：`queued_long` / `queue_wakeup` 计数器；
  `insight/observability/alerts.py` + `deploy/alerts.yml`：长排队告警。

## 3. 测试

`tests/runtime/test_issue_5400_sandbox_queue_loop.py`：停放/到期恢复、
按 `created_at` 唤醒、长排队幂等 + 任务留池、标记语义、attempt 维度、
缺列 no-op、告警三方对齐。既有 #4449/#4814/#3635/#1071/繁忙槽/迁移门禁全部回归。