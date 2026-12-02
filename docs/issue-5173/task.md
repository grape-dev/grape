# Task: Issue #5173

- [x] T1 `classify_worktree_target` 新增 `locked_missing` 决策 + `_registered_worktree_locks` 解析。
- [x] T2 `prepare_worktree_target` locked_missing 处置（unlock → prune → 重放）与 `_unlock_worktree_registration`。
- [x] T3 `_is_already_exists_collision` / `_recover_worktree_already_exists` 合并 locked 原文并解锁后重放。
- [x] T4 新增 `WORKSPACE_WORKTREE_LOCKED` 错误码与人工恢复指引。
- [x] T5 新增 `tests/runtime/test_issue_5173_locked_missing_worktree.py`。
- [x] T6 运行 `test_repogit.py`、`test_issue_3482_workspace_order.py`、`test_issue_2245_git_writable.py`、`test_issue_4353_*`、`test_issue_5173_*` 与 `python3 scripts/check-arch.py`。