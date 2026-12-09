# Tasks: Issue #5193

- [x] 新增 `event_store.find_accepted_a2a_repo_key`（受理事件证据查询，排除失败类状态）。
- [x] 新增 `a2a_repo_scope.resolve_a2a_target`（两侧共用的托管目标判定）。
- [x] `webhook._resolve_a2a_repo_scope` 切到 `resolve_a2a_target`（status/handoff 同口径）。
- [x] handoff `_repo_unregistered` 门禁识别事件证据，跳过重复可达性外呼。
- [x] 新增 `tests/runtime/test_issue_5193_a2a_managed_consistency.py`：
  - 受理事件 → 仓库被视为已知；status 能查到事件；
  - 失败/跳过事件不构成证据；
  - 真未托管两侧一致报错且候选键一致、来源单一。
- [x] 回归：`test_issue_4091_a2a_target_resolution` / `test_issue_671_a2a_repo_fallback` /
  `test_issue_4811_a2a_error_envelope_and_status` / `test_issue_1691_a2a_dispatch_status` /
  `test_issue_5148_a2a_new_event_downstream` 全通过。