# Tasks: Issue #6777

- [x] `_decide_baseline_action` 增加 `reset_after_archive`（dirty + ahead==0）。
- [x] `ensure_workspace_baseline_materialized` 归档 + 清理已归档未跟踪 + reset。
- [x] `worktree_guard.clear_issue_archives` / `issue_archive_dirs`（按 agent 过滤）。
- [x] `workspace/reset` 清理重置前旧归档，新增 `keep_archive` 开关。
- [x] 回归用例 `tests/runtime/test_issue_6777_stale_baseline_dirty_selfheal.py`。
- [x] 关联测试（#2136/#6500/#4429/#6372/#2514 工作区套件、openapi）验证。