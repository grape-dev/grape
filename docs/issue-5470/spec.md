# Spec: Issue #5470 — all_busy 桶容量宽限

## 目标
任务排队判死链路中，`all_busy`（可用引擎全部满载）桶判死前区分「满载但即将释放」与
「容量真不足」：前者授予一次容量宽限继续等待认领，后者才失败并输出 WARNING 容量告警/扩池建议。

## 现状（目标分支 weekly-mys）
- id 轨（`service.py` `_check_stale_queued_tasks`）与 selector 轨仅对 `unclaimed` 走
  `_unclaimed_grace_decision`；`all_busy` 直接 `_fail_task_pool_unclaimed` / `_fail_task_selector`。
- `all_busy` 判定（`_classify_unclaimed_reason`）只取判死时刻 `_real_active_count >= max_concurrent`
  快照，不读释放速率。
- `_real_active_count` 为容量唯一事实源；`busy_slots` 已降级为展示快照，不参与决策。
- `agent_tasks.completed_at` 为既有列，可统计近 N 秒终态释放，无需新增表。

## 范围
### In
- id 轨与 selector 轨 `all_busy` 分支前复用同一决策函数 `_all_busy_grace_decision` +
  `_evaluate_all_busy_grace` 收口，避免两轨决策/告警块漂移。
- 容量事实源沿用 `_real_active_count`；释放速率取 `agent_tasks` 按 `runtime_id` 近 N 秒
  （`status IN TASK_TERMINAL_STATUSES` 且 `completed_at >= cutoff`）统计。终态集合复用单源
  `src/kernel/task_states.py` 的 `TASK_TERMINAL_STATUSES`（含 `timeout_failed` / `blocked`），
  与 `update_task_status` 释放槽位口径一致。
- 宽限标记 `all_busy_grace_at=`（与 unclaimed marker 互不覆盖），写后校验 fail-closed，只授予一次。
  marker 按**排队 episode** 生效（以 `serial_wait_since` 基线圈定）：任务被 claim 后再次回炉/重派，
  基线刷新使旧 marker 过期，新排队 episode 可重新获得一轮宽限；授予时清理旧 marker 避免累积。
- 多主控并发安全：授予 UPDATE 带 `marker 缺省` 谓词，SQL 层面保证两主控只有一方写入成功；
  落败方复读判定为已授予（waiting），不重复授予、也不误判死。无需依赖单主控前提。
- 新增 env：`HEALTH_STALE_QUEUED_ALL_BUSY_GRACE_ENABLED`（默认 1）、
  `HEALTH_STALE_QUEUED_ALL_BUSY_GRACE_SECONDS`（默认 120）、
  `HEALTH_STALE_QUEUED_ALL_BUSY_RELEASE_WINDOW_SECONDS`（默认 30）、
  `HEALTH_STALE_QUEUED_ALL_BUSY_RELEASE_MIN_COUNT`（默认 1）。
- 真容量不足/宽限用尽判死时输出 WARNING 容量告警，含池 tag、引擎实占/max、释放计数、扩池建议。

### Out
- 不改 `unclaimed` 桶既有宽限逻辑（#5360）。
- 不改 `busy_slots` 展示快照语义、设备/引擎侧可用性判定、多主控锁与 claim-by-tag 语义。
- 不新增对外接口。

## 验收
- 满载但一槽在 30s 内释放 → 宽限后成功认领。
- 释放来自 `timeout_failed` / `blocked`（单源终态集合内）同样计入释放速率并获得宽限。
- 真满载且无可释放迹象 → failed 且 reason=`all_busy`，并输出容量告警/扩池建议。
- 释放速率读取失败 → 保守回落原判死逻辑（id 轨与 selector 轨均覆盖）。
- 宽限到期仍满载（exhausted）→ 判死并输出容量告警。
- 多主控并发仅一方授予（UPDATE marker 缺省谓词；落败方 waiting，不误判死）。
- 回炉后新排队 episode 旧 marker 过期，可再获一轮宽限。
- 宽限 marker 未落库 → 拒绝授予并立即判死（fail-closed）。
- 容量告警含池 tag、引擎实占/max、近窗口释放计数、扩池建议（测试断言各字段）。
- selector 轨判死/告警/读失败均有用例覆盖。
- 现有相关测试通过，新增测试覆盖上述分支。

## 风险
- 改动调度主循环判死分支 → 补充分支测试，判死保持幂等。
- 宽限延长导致任务滞留 → 只授予一次 + 阈值可配置 + 开关可关。
- 释放速率查询开销 → 限定 `runtime_id` 集合 + 时间窗走既有索引，读失败保守回落。