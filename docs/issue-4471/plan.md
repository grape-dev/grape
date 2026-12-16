# Plan: Issue #4471 — 排队段可观测与超时信号覆盖

## 方案选择

采用**无迁移**方案（上一轮 coding 的既定结论）：不新增 `claimed_at/session_created_at/task_started_at` 列，
全部时间线由现有列派生。理由：

1. 生产 `agent_tasks` 已有 `created_at / serial_wait_since / started_at / completed_at`，
   足以还原「入队 → 启动」段；认领时刻确实缺失，但伪造一个列会增加迁移与回滚风险（AGENTS.md §7）。
2. `task_messages.min(created_at)` 是会话建立的可靠近似，无需新列。
3. 读模型派生对历史行天然兼容（回退 + `estimated` 标注），避免一次性回填。

## 模块划分

| 文件 | 职责 |
|------|------|
| `src/domains/runtime/engine/queue_timeline.py` | 纯函数：四时刻时间线、排队基线、等待阶段分类（单一口径） |
| `src/domains/runtime/engine/waiting_claim.py` | 扫描器：候选集、阈值、串行留痕、幂等信号、可选判死 |
| `src/domains/runtime/engine/cleanup.py` | 把扫描器接入 `sweep_tasks_loop` 与 `sweep_tasks_once` |
| `src/domains/runtime/public/__init__.py` | `alerts_task_waiting_claim`（告警指标）+ `queue_triage`（面板查询原语） |
| `src/domains/runtime/event_store.py` | 终态收口校正 `events.started_at` |
| `src/domains/runtime/routes/events.py` | 事件详情返回 `queue_timeline` 与平铺三项 |
| `src/domains/insight/observability/__init__.py` | 指标 `grape_task_waiting_claim_total` + `record_task_waiting_claim` |
| `src/domains/insight/observability/alerts.py` | 种子规则 `task_waiting_claim` + 指标采集 |
| `src/domains/insight/routes/observability.py` | `GET /api/obs/queue-triage` |

## 关键口径

* 排队基线 = `max(created_at, serial_wait_since)`（与 service 900s 硬窗口同尺，回炉/重派会刷新）。
* `queue_wait_seconds`：已启动 = `started_at - baseline`；未启动 = `now - baseline`。
* 阶段阈值：`waiting_claim` 900s、`claimed_no_session` 600s；`serial_session` 只留痕。
* 判死开关：`WAITING_CLAIM_FAIL_ENABLED`（默认 0），与 #3635 判死策略解耦。
* 事件 `started_at` 校正条件：终态、`duration` 非空、`task_id` 有效、事件
  `started_at` 为空或等于 `created_at`（未被后续更新）——只改新数据。

## 风险与回滚

* 扫描器默认只写 `errors` 诊断标记与 WARN/指标，不改任务状态 → 关闭
  `WAITING_CLAIM_SWEEP=0` 即完全停用，无数据迁移、无 schema 变更。
* 面板接口只读，越权仓库 404；空可见范围返回空结果，不降级为全量。
* 事件 `started_at` 校正不影响 `duration/completed_at`，历史数据不变。