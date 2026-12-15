# Plan: Issue #6678

## 方案

1. `src/kernel/issue_ident.py` 新增 `event_seq_domain()` / `event_seq_domain_fields()`，
   判据复用 `is_autopilot_event_seq`，产出 `seq_domain` 与 `no_seq_mapping`（仅 seq 为 0）。
2. 任务视图组装处铺开该投影：`runtime.py` 的 `get_task_detail`、`list_runtime_tasks`，
   `tasks.py` 的 `get_current_task`；`event_seq` 数值原样保留，纯增字段。
3. `events.py` 的 `get_event_detail` 在 `row is None` 分支按域前置判定，仍抛 404，
   响应体增域字段；与 #6617 的 `task_id_fallback` 并存。
4. 依赖对齐：#6617 已在同文件改动 404 分支，本分支先吸收其提交再叠加，避免二次冲突。

## 验证

- `tests/runtime/test_issue_6678_seq_domain.py` 覆盖 autopilot/zero/live 三态与
  events detail 的分域 404。
- 回归：`test_issue_6617_event_seq_domain.py`、`test_issue_4162_seq_scope_source.py`、
  `test_issue_6083_task_detail_access.py`。