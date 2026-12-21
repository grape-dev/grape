# Plan: Issue #6549 — 预置 worktree core.askpass 以支持自动鉴权 push

## 根因

askpass 脚本已落盘，但 linked worktree 未配置 `core.askpass`，git 不会调用脚本；
仅注入 `BOT_GITCODE_TOKEN` 时 push 报 `could not read Username`。

## 方案

- `_write_askpass_script(common_dir, repo_key)`：在共享 git 目录写脚本（必要时加
  sh wrapper），只从 env 读凭据。
- `_configure_worktree_askpass(issue_dir, repo_key)`：
  - `git rev-parse --git-common-dir` 定位 common git dir；
  - 写脚本后 `git config core.askpass <script>`，再 `--get` 回读校验；
  - 任一环节失败只告警、返回空串，不阻断建树。
- `ensure_issue_worktree` 在建树/复用路径调用该配置。
- 不采用 per-worktree 配置（`extensions.worktreeConfig`），避免 common
  `core.bare=true` 让 linked worktree 报 `must be run in a work tree`。

## 测试

`tests/runtime/test_repogit.py::test_worktree_core_askpass_uses_only_bot_token`：
校验 `core.askpass` 位于 common git dir、可执行，且仅凭 `BOT_GITCODE_TOKEN` 回显凭据。