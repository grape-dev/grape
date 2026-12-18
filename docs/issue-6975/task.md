# Issue #6975 — 任务拆解

- [x] `cascade.py::is_sourceless_compensation` 对 `cascade_converge` 归因返回 False
- [x] `service.py::_event_failure_phase` 读取既有归因并参与补偿文案
- [x] `service.py::_persist_cascade_failure_phase_with_retry` 独立事务 + 锁外退避
- [x] `converge_event_to_task` / `update_task_status` 提交后补写 `failure_phase`
- [x] `cascade_converge_metrics` 增加 `observe_report` 与 `lock_conflict` reason
- [x] 回归测试 `tests/runtime/test_issue_6975_terminal_report_lock_attribution.py`
- [x] 现有终态收敛测试（#5166/#6669/#6745/#6784）通过