# Task: Issue #5027

- [x] 新增 `resolve_git_context` / `_git_path`：Git 上下文单一出口（含 `refs/stash`）。
- [x] `ensure_worktree_git_writable`：共享 `refs/stash` + 多 worktree → 会话 gitdir 隔离。
- [x] 隔离迁移保留 hooks（`core.hooksPath`）与用户 git 身份。
- [x] stash 元数据不可写 → fail-closed（不迁移/不清空，标注 stash_disabled + 降级路径）。
- [x] `inject_git_write_context` 注入 `GRAPE_GIT_STASH_*` 与 prompt 降级提示。
- [x] 回归测试：`tests/runtime/test_issue_5027_stash_git_context.py`
      （上下文同源 / 多 worktree push→list→show→pop 不串台 / fail-closed / env 注入）。
- [x] 现有测试：test_repogit / #2245 / #3482 / #4353 / #3752 全绿；make lint、check-arch 通过。