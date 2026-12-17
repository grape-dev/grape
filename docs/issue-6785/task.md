# Task: Issue #6785

- [x] `worktree_failure_error` 阶段归因优先，拒绝降级不覆盖阶段码
- [x] `worktree_failure_code` 同口径
- [x] `mark_degrade_refused` 缺省码改 `WORKSPACE_UNCLASSIFIED`
- [x] `inject_git_write_context` 缺省码同步
- [x] 新增超时 + 拒绝降级并存回归用例
- [x] 回归 #5006/#6224/#6100/#6132/#4353/#3923/#5056/#5180/#5173/#5359/#6118/#6506/#5176