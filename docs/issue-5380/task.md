# Tasks: Issue #5380

- [x] failure_info.py：工作区阶段异常判据（复用 parse_baseline_error_text + baseline unavailable 错误码）
- [x] failure_info.py：四收口入口统一优先级（显式 cause > 阶段异常 > 退出码）
- [x] failure_info.py：保留 cause / upstream_error_type，真实终止不回归
- [x] failure_info.py：classify_root_cause（workspace / engine / dispatch）
- [x] runtime/public + dashboard：failed_tasks 带出 failure_info
- [x] events_view：task_failed 新增 root_cause，detail 不变
- [x] tests：新增归因收敛与 obs 集成用例
- [x] 回归：3433 / 4448 / 4902 / obs events
- [x] 门禁：make lint、scripts/check-arch.py