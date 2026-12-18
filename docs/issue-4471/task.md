# Task: Issue #4471

1. [x] 读 Issue/Spec/方案评论，复核 seq=114575 双时钟与超时未触发证据。
2. [x] 新增 `queue_timeline.py`：四时刻时间线 + `queue_wait_seconds` + 等待阶段分类（纯函数）。
3. [x] 新增 `waiting_claim.py`：900s/600s 扫描、串行留痕、幂等信号、可选判死开关。
4. [x] `cleanup.py` 接入两处 sweeper（loop + once）。
5. [x] `runtime.public` 新增 `alerts_task_waiting_claim` 与 `queue_triage`。
6. [x] `event_store` 终态校正 `events.started_at`；事件详情返回 `queue_timeline` + 平铺三项。
7. [x] 观测指标 `grape_task_waiting_claim_total` + 种子告警规则 `task_waiting_claim`。
8. [x] 新增 `GET /api/obs/queue-triage`（可见性同 `/api/obs/overview`）。
9. [x] 测试：时间线派生、扫描器（阈值/串行/幂等/判死开关）、事件详情字段。
10. [ ] 自审查（5 轴 + 开源前置增量检查）→ 建 PR → 通知 QA。