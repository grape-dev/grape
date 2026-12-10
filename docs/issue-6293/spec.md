# Spec: Issue #6293 — worktree gitdir 只读处理增量回流（reland #2701）

> 目标分支：weekly-mys（运行时 GRAPE_WORK_BRANCH 权威值，勿在 dev 开发）

## Objective
- 将旧单 #2701（PR #1486 交付，arch11 基线废弃后悬空）中尚未在目标基线落地的
  worktree gitdir 只读处理增量，按原 PR 语义重新落地。
- 用户价值：只读 codebase 卷上建树后，`git config/fetch/commit/push` 可正常执行，
  coding 全链路不再因 gitdir 不可写而失败。

## In Scope
1. 探测面命名：为 `config.lock` / `FETCH_HEAD`（O_APPEND 试打开）等具体写入面给出
   失败理由命名；整卷只读时聚合 `surfaces=... errno=...`。
2. 结构化 reason_code（worktree_readonly / shared_gitdir_invalid 等）+ key=value 日志。
3. 复用路径就地重建 `_rebuild_worktree_gitdir_in_place`（clone --shared --bare；
   reset --mixed 不覆盖工作区）。
4. 只读基线跳过 `fetch --prune`（避免三次重试后 None 诱发 agent 现场 clone）。

## Out of Scope
- 不重做已随 #2245/#1309 系落地的核心面（ensure_worktree_git_writable /
  probe_git_write / _relocate_gitdir_to_session）。
- 不变更可写基线的正常路径行为。

## Acceptance
- [ ] 只读 codebase 卷上建树后 git config/fetch/commit/push rc=0
- [ ] 复用会话 gitdir 不可写时自动就地重建并记录 reason_code
- [ ] 可写基线行为不变（回归用例通过）
- [ ] 新增测试覆盖只读判定 / 重建 / reason_code
- [ ] 日志含结构化 reason_code 与 key=value 字段