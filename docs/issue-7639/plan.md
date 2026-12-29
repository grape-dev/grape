# Plan: Issue #7639 — 推送失败后未归档未推送提交

## Root Cause
- 终态清理先检查在飞会话（`defer_workspace_reset_if_in_flight` / `workspace_children_live`），
  推迟时直接返回，不产 `worktree.bundle`；`ls-remote` 不可核对的路径同样在归档前返回。
- 待复核只重查 PR，不尝试用归档 bundle 重推；无 bundle 无 PR 时无限 pending。
- `service._normalize_message` 未把工具结果 stderr 写入 `task_messages.output`。

## Approach
### A
- `worktree_guard`：`_build_reset_record` 记录工作区路径与现场指纹；新增
  `archive_worktree_before_reset_idempotent()`，按 `task_id + worktree + head/脏状态`
  复用已成功的归档快照（现场变化即重新归档），避免重复归档；复用现有 HEAD 链
  bundle 与保留份数裁剪。
- `repogit`：`defer_workspace_reset_if_in_flight()` 先调用幂等归档入口再
  `record_deferred_reset()`（deferred 记录携带 archive/bundle 路径）；
  `cleanup_issue_worktree()` 与 `remove_issue_worktree_if_pushed()` 在清理、推迟或
  不可核对返回前先归档，后续清理复用同一快照。

### B
- `delivery_verify`：待复核无 PR 时查最近归档 bundle；存在且尚未尝试过则调用
  `repush_archived_bundle(open_mr=True)` 一次，成功后重查 PR。仍无 PR（含无
  bundle、bundle 重推失败/403）记录 `recheck_rounds`，达到
  `GRAPE_DELIVERY_RECHECK_MAX_ROUNDS`（默认 3）后把记录改为终态错误码、写入可操作
  `next_step` 并追加事件。既有 repush 路由鉴权不收紧/不放松。

### C
- `service.report_messages` 处理工具消息时按 `tool_call_id` / 最近工具命令关联
  push/fetch 工具调用；`_normalize_message` 将对应 stderr/输出写入 `output`，保留
  既有脱敏与其它消息形态。

## Tests
- `tests/runtime/test_issue_7639_archive_bundle_repush.py`：归档、推迟重置、自愈重推、
  有界终态、push/fetch stderr 落库与回归。