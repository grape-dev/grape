# Task: Issue #6407

- [x] 新增 `a2a_dispatch_rate_limit.py`：滑动窗口准入 + 配置 + 批量汇总
- [x] `run_a2a_dispatch` 派发前准入，超限转持久 `rate_limited` queued
- [x] `event_store` 排队函数支持 `queue_kind` / `defer_seconds`
- [x] `event_pipeline` 巡检按 `_not_before` 续投 `rate_limited` 行；drain 重新过准入（`admit=True`），未获准入者留 queued
- [x] `a2a_dispatch_compensate` 取消判定 + `cancelled + retryable` 收敛
- [x] listener 失败/未知/异常路径接入取消分支
- [x] `webhook` 响应回显 `summary/items`
- [x] `handoff_metrics` 限流 / 取消指标
- [x] 单测 `tests/runtime/test_issue_6407_a2a_dispatch_rate_limit.py`（13 passed，含 318 事件端到端回归）