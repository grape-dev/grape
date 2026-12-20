# Plan: Issue #7064 — 检出根注入语义修正与装配自检

## 实现路径
1. **常量与出口**（`src/domains/runtime/engine/repogit.py`）
   - `WORKTREE_DIR_ENV=GRAPE_WORKTREE_DIR`；自检键 `GRAPE_GIT_WORKTREE_CHECK` /
     `GRAPE_GIT_WORKTREE_CHECK_REASON`。
   - `_inject_worktree_env(env, wt)` 单点写入两变量（同一个 worktree 根）。
   - `_clear_worktree_env(env)` 供错挂/冲突/缺失分支清空，避免残留上一轮值。

2. **装配自检**
   - `worktree_checkout_selfcheck(wt, injected_dir, token)`：在注入根执行
     `rev-parse --is-inside-work-tree`；false 时回看 case 目录 `resolve_gitdir()`
     是否有 `HEAD`，有则 `recovered`，无则 `missing`。
   - `inject_git_write_context`：自检结果 `missing` 且 status 报可写 → 降级
     `mode=missing`；`recovered` → 只告警不判 absent；结论注入 env。

3. **测试**
   - `tests/runtime/test_issue_7064_worktree_dir_env.py`：两变量指向 worktree 根、
     探针 true、gitdir 注入时 recovered、非 worktree 目录 missing、自检失败降级。
   - 既有 `test_issue_6148` 的 `GRAPE_GIT_DIR` 断言改为 worktree 根（真实 gitdir 从
     status 断言）；`test_issue_3752` 错挂分支断言两变量均为空。

4. **文档**
   - 本目录 spec/plan/task + 函数 docstring 标注 `GRAPE_GIT_DIR` 与
     `GRAPE_WORKTREE_DIR` 的语义边界。

## 影响面
- `src/domains/runtime/engine/repogit.py`：会话环境注入与自检。
- `tests/runtime/test_issue_6148_coding_gitdir_session.py`、
  `tests/runtime/test_issue_3752_session_repo_binding.py`：语义断言更新。
- `tests/runtime/test_issue_7064_worktree_dir_env.py`：新增覆盖。

## 验证
- `python3 -m pytest tests/runtime/test_issue_7064_worktree_dir_env.py
  tests/runtime/test_issue_6148_coding_gitdir_session.py
  tests/runtime/test_issue_3752_session_repo_binding.py
  tests/runtime/test_issue_6293_gitdir_readonly.py -q`
- `make lint`