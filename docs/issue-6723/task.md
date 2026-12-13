# Task: Issue #6723

| # | 任务 | 验证 |
|---|------|------|
| 1 | `_require_runtime_owned()` 改 `_domain_cursor("runtime")` | grep 无 `db.cursor()` 残留于该函数；case9 403 不变 |
| 2 | `_require_runtime_owned_uid()` 同改 | 同上 |
| 3 | `service.lookup_task_by_event_seq` 实现（#6375） | case7/8/10/12 绿 |
| 4 | 回归：`tests/runtime/test_issue_520_bound_claim.py` 全量 | Ran N tests, OK |
