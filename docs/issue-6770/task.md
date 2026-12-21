# Tasks — Issue #6770

- [x] `deps.require_runtime_read`：user_scope 身份 + worker 会话放行，接管会话拒绝。
- [x] `task_access.session_task_runtime_binding` / `ensure_session_runtime_read`：worker 视图收窄到自身 runtime。
- [x] `list_runtime_tasks` / `machine_health_detail` 改依赖并接入会话归属校验。
- [x] 新增 `tests/runtime/test_issue_6770_worker_runtime_read.py`（授权边界 + 跨 runtime）。
- [x] 同步既有鉴权覆盖：`test_issue_6698_task_read_visibility`、`test_issue_6678_seq_domain`。
- [x] 回归：`test_issue_6698` / `test_issue_6678` / `test_issue_4846` / `test_issue_1104`（后两者除既有 env 失败外）通过。