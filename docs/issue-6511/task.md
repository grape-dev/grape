# Issue #6511 任务拆解

| 任务 | 状态 | 落地 |
|------|------|------|
| T1 失败归因关联字段 | 完成 | `failure_info.py::attach_failure_context`；`parse/finalize` 保留新键 |
| T2 补偿透传原始证据 | 完成 | `failure_info_for_compensation`；`_fetch_original_task_failure`；`_cascade_event_terminal_impl` 接入 |
| T3 失败路径附加上下文 | 完成 | `fail_task` 写终态前附加 last_known_event 与 original task/event |
| T4 sweeper 精确回读 | 完成 | `cleanup._recover_stuck_events` 传原任务 id |
| T5 测试 | 完成 | `tests/runtime/test_issue_6511_original_failure_passthrough.py`（5 用例） |

## 验证命令

```bash
python3 -m pytest tests/runtime/test_issue_6511_original_failure_passthrough.py \
  tests/runtime/test_issue_3433_failure_info.py \
  tests/runtime/test_issue_5166_terminal_atomic_convergence.py \
  tests/runtime/test_fail_task_idempotent.py -q
```

基线既有失败（非本单改动）：`tests/runtime/test_issue_1938_cascade_compensation.py` 的
`record_compensation` 空操作与展示层 `result_kind` 断言 4 条（见 docs/issue-5166 记录）。