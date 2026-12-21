# Plan: Issue #6785 — 阶段归因优先，拒绝降级只补上下文

## 1. 错误码取舍（repogit）

- `worktree_failure_error` 与 `worktree_failure_code` 共用 `_worktree_error_code(fail, refused)`
  单一取舍：以失败现场的阶段码
  （`repo_base` 的 `GIT_FETCH_TIMEOUT` / `GIT_FETCH_NETWORK` / `GIT_DISK_FULL` / 凭据码）
  为主；阶段码缺失时才回落到本轮拒绝降级码，保证错误面与结构化 `error_code` 同口径。

## 2. 消除隐式冲突归因

- `mark_degrade_refused` 的 `code` 缺省落显式 `WORKSPACE_UNCLASSIFIED`；真冲突调用方
  仍显式传冲突/锁定码，不受影响。
- `inject_git_write_context` 的拒绝降级码直接取 `refused["code"]`：该字段恒非空，
  此处不设缺省。

## 3. 测试

- 新增 `tests/runtime/test_issue_6785_repo_base_timeout_error_code.py`：真实建基线后
  令 fetch 超时同时让 `worktree add` 失败触发拒绝降级，断言错误面、结构化码与任务
  阻断结果三处均为 `GIT_FETCH_TIMEOUT` 且不含 `WORKSPACE_WORKTREE_CONFLICT`。
- 回归 #5006 / #6224 / #6100 / #6132 / #4353 / #3923 / #5056 / #5180 / #5173 /
  #5359 / #6118 / #6506 / #5176。