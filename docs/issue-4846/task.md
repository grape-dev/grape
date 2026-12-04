# Tasks: Issue #4846 拆解与执行记录

- [x] T1 写口：`_requeue_no_progress` 归零前保留 last_runtime_id（errors 诊断槽，未认领轮次沿用旧值）
- [x] T2 收口：`_finalize_no_progress` 回填任务行 runtime_id + `record_task_failed` 归因非 0
- [x] T3 读口：新增 `_terminal_task_ids_by_event_engine` 单一来源归属函数（events.runtime 实例名 → resolve_instance_id）
- [x] T4 读口：`/runtimes/{rid}/tasks` 与 `/credentials/{cid}/tasks` 接入兜底（--status 口径一致）
- [x] T5 回归用例：tests/runtime/test_issue_4846_no_progress_attribution.py（10 例全绿）
- [x] T6 守卫套件：test_issue_3741/2793（58 通过）、test_repogit/3482/2245（70 通过）、check-arch PASS、make lint PASS
