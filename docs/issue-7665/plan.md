# Plan: Issue #7665

## 方案
1. `im/notify.py` 新增 `enqueue_user_notify_outcome`：返回带类型的 `NotifyOutcome`
   （`state ∈ {queued,no_target,no_user,send_failed}` 与 `reason`）；`enqueue_user_notify`
   仍返回布尔（`handled`），所有既有调用方语义不变。`active_targets` 解析失败抛出，
   由 outcome 映射为 `target_resolution_error`。
2. `issues_center.maybe_notify_review_point_status` 的 awaiting 分支改用 outcome；
   `state != queued` 时调用降级记录，有目标成功入队不记录。
3. `im/outbox.py` 在 awaiting 通知重试耗尽（`mark_failed_many` 终态）与过期
   （`expire_overdue` / `claim_batch`）时记录 `reason=send_failed` 降级事实。
4. `insight/observability/notify_degraded.py`：`record_notify_degraded` 通过
   `record_observability_timeline` 写系统留痕事件（`runtime_blocked`，标题「通知未送达」，
   payload 带 issue_number/user_id/reason/kind），按 Issue/原因/kind + 时间窗
   生成幂等键聚合限频，并累加 `grape_notify_degraded_total{reason,kind}`。
5. 降级事件挂在 Issue 时间线上，等待卡（需求卡）可显式看到未送达标识。

## 回退路径
- 任一记录/指标失败只告警，不阻断 awaiting_input 状态迁移与通知入队。
- 无目标不再触发 outbox 行；有目标时保持原有 enqueue 行为与返回值语义。
