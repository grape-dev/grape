# Plan: Issue #5470

## 实现路径
1. `src/domains/runtime/engine/service.py` 新增 all_busy 宽限配置常量（env 开关/阈值/释放窗口/最小释放数）。
2. 新增 `_recent_release_count(c, engine_ids, window)`：限定 `runtime_id` 集合 + 时间窗统计
   `completed_at` 终态数，走 `idx_agent_tasks_runtime_status`；读失败返回 `None` 保守回落。
3. 新增 `_all_busy_grace_decision(c, task_id, engine_ids, track)`：复用 `_read_task_errors` +
   `append_diag` 写后校验 fail-closed；返回 granted/waiting/exhausted/no_capacity/disabled。
4. 新增 `_log_all_busy_capacity_alert(...)`：真容量不足判死时输出 WARNING（池 tag、实占/max、释放计数、扩池建议）。
5. id 轨 `all_busy` 分支前调用决策：granted/waiting 跳过判死；exhausted/no_capacity 判死并附注 + 告警。
6. selector 轨新增 `_selector_candidate_engine_ids` 取候选集，复用同一 `_all_busy_grace_decision`；
   判死文案追加宽限/容量不足说明。
7. 保持 `_real_active_count` 为唯一事实源，不读 `busy_slots`；不新增表/接口。

## 测试
- 新增 `tests/runtime/test_issue_5470_all_busy_capacity_grace.py`：
  近窗口释放→宽限后认领、真满载告警判死、速率读失败保守判死、宽限只授一次、marker 未落库 fail-closed、selector 轨复用。
- 回归：`test_issue_5360_unclaimed_grace.py`、`test_issue_3635_queue_claim_judgement.py`、
  `test_issue_1487_local_engine_reachability.py`；门禁 `make lint` + `scripts/check-arch.py`。

## Env
- `HEALTH_STALE_QUEUED_ALL_BUSY_GRACE_ENABLED`（默认 1）
- `HEALTH_STALE_QUEUED_ALL_BUSY_GRACE_SECONDS`（默认 120）
- `HEALTH_STALE_QUEUED_ALL_BUSY_RELEASE_WINDOW_SECONDS`（默认 30）
- `HEALTH_STALE_QUEUED_ALL_BUSY_RELEASE_MIN_COUNT`（默认 1）
## 复审修复（QA 两轴意见）
1. `_recent_release_count` 终态集合改用参数化 `TASK_TERMINAL_STATUSES`（含 timeout_failed/blocked），
   注释更正为「(runtime_id,status) 前缀过滤 + completed_at 回表」，去掉函数内重复 datetime import。
2. `_selector_candidate_engine_ids` 收敛为 `_classify_selector_unclaimed_reason` 的单一候选入口；
   id/selector 双轨 all_busy 决策+告警抽 `_evaluate_all_busy_grace`，防两轨漂移。
3. 授予 UPDATE 增加 marker 缺省谓词（多主控只有一方 rowcount>0，落败方复读 waiting）；
   marker 以 `serial_wait_since` 圈定排队 episode，回炉/重派后旧 marker 过期可再授予，授予时清理旧 marker。
4. 容量告警复用决策已算出的释放数，引擎 name/max 与实占均批量查询，消除 db_lock 内 N+1。
5. 测试补齐：timeout_failed/blocked 释放、exhausted 判死+告警、selector 判死/告警/读失败、
   并发双授予、旧 episode marker 过期、告警字段（池 tag/实占/max/释放计数）断言。
