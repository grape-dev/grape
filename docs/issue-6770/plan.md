# Plan — Issue #6770

## 鉴权层

- `src/api/deps.py::require_runtime_read`：`is_worker_session(user) or has_capability(user, USER_SCOPE)`
  放行；否则 403 `CAPABILITY_REQUIRED`（与 `require_no_session_token` 同文案）。

## 归属判定层

- `src/domains/runtime/task_access.py::session_task_runtime_binding(user)`：
  worker 会话经 `task_brief_row` 反查自身任务的 `runtime_id`，并区分未绑定的成因。
- `ensure_session_runtime_read(user, runtime_id)`：
  - 非 worker → 返回 False（走账户级 `task_visible`）；
  - worker 且未绑定 runtime → 403 `RUNTIME_READ_UNBOUND`；
  - worker 且目标 runtime 不同 → 403 `RUNTIME_READ_FORBIDDEN`；
  - 一致 → 返回 True（整机视图）。

## 端点层（`src/domains/runtime/routes/runtime.py`）

- `list_runtime_tasks`：依赖改为 `require_runtime_read`；worker 视图跳过逐任务账户过滤。
- `machine_health_detail`：依赖改为 `require_runtime_read`；先做会话归属校验，再走存在性 404。

## 测试

- `tests/runtime/test_issue_6770_worker_runtime_read.py`：自身 runtime 可读（含同机跨账号任务）、
  跨 runtime 403、未认领 403、接管会话 403。
- 更新 `test_issue_6698_task_read_visibility.py` / `test_issue_6678_seq_domain.py`
  的鉴权覆盖：端点鉴权依赖已由 `require_no_session_token` 换成 `require_runtime_read`。