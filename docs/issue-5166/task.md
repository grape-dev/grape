# Issue #5166 任务拆解

| 任务 | 状态 | 落地 |
|------|------|------|
| T1 同事务收敛 | 完成 | `service.update_task_status` 终态段循环：级联未收敛即 rollback + 重试；`converge_event_to_task` 同样事务化 |
| T2 幂等收敛补强 | 完成 | 事件终态前置判定 → noop；已终态不重写 result/completed_at |
| T3 退避重试 + failure_phase | 完成 | `cascade.atomic_retry_attempts/atomic_retry_delay`；耗尽写 `events.failure_info.phase=cascade_converge` |
| T4 result 语义解耦 | 完成 | 真实结论回填优先；补偿文案保留但由 `cascade_reason/result_kind` 承载语义 |
| T5 测试 | 完成 | 新增 `test_issue_5166_terminal_atomic_convergence.py`（6 用例） |

## 验证命令

```bash
python3 -m pytest tests/runtime/test_issue_5166_terminal_atomic_convergence.py \
  tests/runtime/test_issue_3877_cascade_events_columns.py \
  tests/runtime/test_issue_4350_cascade_terminal_arity.py -q
```

基线既有失败（非本单改动）：`tests/runtime/test_issue_1938_cascade_compensation.py` 中
`record_compensation` 空操作 / 展示层 `result_kind` 断言、`test_3927_lock_scope.py` 与
`test_ghost_running_started_at.py` 的 fake schema 缺 `started_at`、`make lint` 的
`src/domains/runtime/agents/sandbox/ledger.py::_env_int` 重复定义。