# Issue #6975 — 方案设计

## 根因

`_cascade_event_terminal` 的终态 UPDATE 遇 1205 行锁只返回失败，重试耗尽后的
`_persist_cascade_failure_phase` 与失败的 UPDATE 共用同一事务/行锁，会再次 1205，
导致「任务终态已提交、事件仍 running、归因未落库」。sweeper 后续收敛读不到归因，
把锁中断补偿写成无源「系统补偿，原始回报丢失」。

## 改动

1. **归因透传**：`converge_event_to_task` 与 `_cascade_event_terminal_impl` 读取事件
   `failure_info.phase`，作为 `converge_terminal(original_reason=...)` 的输入；文案写出
   `未收敛原因=cascade_converge`，并对失败终态保留 `error_code=CASCADE_CONVERGE_FAILED`、
   `original_report_missing=False`。
2. **锁超时退避**：任务终态提交后用独立事务写 `failure_phase`，以
   `atomic_retry_attempts`/`atomic_retry_delay` 重试，sleep 全程在 `db_lock` 外；耗尽后
   以 `stage=cascade_failure_phase` 记指标。
3. **可观测**：`grape_event_terminal_report_total{outcome=backfilled|compensated|
   compensated_attributed}` 支撑回报成功率与补偿行占比；1205/1213 归入
   `lock_conflict` reason。

## 风险

- 补偿语义变化只影响 `cascade_converge` 归因的事件，普通无源补偿行为不变。
- failure_phase 后置写入与动工终态非同一事务：归因为 best-effort，任务终态仍必定提交。