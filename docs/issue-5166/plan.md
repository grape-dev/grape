# Issue #5166 方案设计

## 方案概述

1. **事务化收敛（T1）**
   - `update_task_status` 终态段把「任务终态 UPDATE + 事件终态级联 + 提交」视为一个原子单元。
   - 级联后回读事件状态：仍活跃 = 本事务未原子完成 → `rollback`，锁外短退避后重跑终态段。
   - 事件已终态/不存在（幂等 noop）不算失败，正常提交。

2. **幂等收敛补强（T2）**
   - `_cascade_event_terminal_impl` 对已终态事件保持 noop（不重写、不投递副作用）。
   - `converge_event_to_task` 先判事件终态，已终态直接返回 `noop`；仅写失败才重试。

3. **退避重试 + failure_phase（T3）**
   - `cascade.atomic_retry_attempts()` / `atomic_retry_delay()`：默认 3 次、指数短退避（默认 50ms 起，封顶 500ms），env 可覆盖。
   - `update_task_status` 级联调用带 `ignore_backoff=True`：本次是全新终态回报，需穿透 #4350 的按 seq 退避，避免被短路成中间态。
   - 重试耗尽：任务终态仍提交（否则回报整体丢失并被超时判死），同时写
     `events.failure_info.phase=cascade_converge`、`error_code=CASCADE_CONVERGE_FAILED`。
   - `_cascade_event_terminal_impl` 后续合成补偿时保留 `cascade_converge` 阶段，供 sweeper 精确归因。

4. **result 语义解耦（T4）**
   - 有真实结论（`agent_tasks.result_text`）时事件 result 回填真实结论（`cascade_reason=report_missing_backfilled`），不出现补偿文案。
   - 无真实结论时保留补偿文案用于可观测，但由 `cascade_reason` / `result_kind` 标记为系统补偿，不计入 Agent 结论口径。

## 事务/锁序

`db_lock → event_lock(seq)` 不变；重试在释放 `db_lock` 之后退避，避免长时间持锁放大锁风暴。

## 测试

`tests/runtime/test_issue_5166_terminal_atomic_convergence.py` 覆盖 AC1–AC4 与 T4；
`tests/runtime/test_issue_3877_cascade_events_columns.py` 的失败计数断言放宽为「至少 +1」（重试会多次计数）。

## 风险

| 风险 | 缓解 |
|------|------|
| 重试延长终态写延迟 | 仅 DB 写失败时重试、上限 3 次、毫秒级短退避 |
| 耗尽后仍留中间态 | 写 `cascade_converge` 归因，sweeper 可精确识别而非笼统回报丢失 |
| 幂等回归 | 事件终态判据前置，已终态不调用写路径 |