# Tasks — Issue #6698

- [x] `task_access.py`：新增用户面可见性谓词 `load_user_visibility` / `task_visible`，
  `ensure_task_user_access` 改用同一谓词并补引擎凭据/设备锚。
- [x] `task_access.py`：用户面拒绝计入 `grape_runtime_task_access_denied_total{reason}`。
- [x] `routes/runtime.py`：`get_task_status` 增加归属守卫。
- [x] `routes/runtime.py`：`list_runtime_tasks` / `list_credential_tasks` 按谓词过滤。
- [x] 新增 `tests/runtime/test_issue_6698_task_read_visibility.py`。
- [x] 回归：`test_issue_6083_task_detail_access`、`test_issue_4846_no_progress_attribution`、
  `test_issue_6678_seq_domain`、`test_issue_4422_task_env_access` 通过
  （4422 中 `test_create_persists_org_id_from_dependency` 为既有失败，与本改动无关）。