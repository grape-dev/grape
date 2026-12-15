# Issue #6669 任务拆解

- [x] 核对 dev/weekly-mys 已有 `FAILURE_PHASE_CASCADE_CONVERGE`、`ERROR_CODE_CASCADE_CONVERGE_FAILED` 与退避参数，确认主路径已同事务收敛。
- [x] `cascade.py` 抽取 `converge_terminal` 覆盖成功/失败/超时/取消，并透传原始错误与最后已知事件。
- [x] `service.py` 统一收敛写入点；`result_text` 为空时回填最后一条 agent 文本；sweeper 合成前检查活跃主控。
- [x] `cleanup.py` sweeper 事件回收使用 `TRIGGER_SWEEPER`，并周期执行发布校验。
- [x] 新增无源补偿计数指标与 `audit_sourceless_cascade_compensations` 告警。
- [x] 新增 `tests/runtime/test_issue_6669_cascade_full_paths.py` 覆盖四类终态、补偿透传、活跃主控闸门与发布校验。
- [x] 回归 `test_issue_5166_terminal_atomic_convergence`、`test_issue_6511_original_failure_passthrough`、`test_issue_3877_cascade_events_columns`、`test_issue_3834_takeover_cascade_chain`、`test_cascade_selfreport_2524`。