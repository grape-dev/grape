# Spec: Issue #6036 — 快照提交排除敏感与运行时路径 + 凭据 fail-closed

## Objective

工作区快照/检查点/自动提交在 add 阶段排除 `GIT_DIR`（含会话级 `.git-session`）、
`.grape/` 运行时目录与 `.grape-sess-*.tok` 会话凭据；提交前按字节分块扫描**整个**暂存
blob（含 UTF-16/二进制），命中凭据模式或无法完整扫描即 fail-closed 中止并告警；
补齐只读 gitdir 受支持提交路径与污染会话清理文档。

## Scope

### In Scope
- `worktree_guard.stage_snapshot_paths` / `snapshot_commit`：登记 exclude、`git add -A`
  后移除敏感路径、扫描暂存 blob，凭据命中、读取失败或超限均阻断提交。
- `repogit._prepare_session_gitdir` / `_exclude_marker_in_git`：把 token、`.grape/`、
  会话 gitdir、marker/lease/askpass 写入 per-worktree `info/exclude`。
- 服务端自动提交（linked-repo PR）改用安全暂存入口，阻断时不上传。
- 文档：只读 gitdir 受支持提交路径、污染会话清理/凭据恢复指引。

### Out of Scope
- 只读 gitdir 写失败的根因修复（#2245/#3482/#4972 已覆盖）。
- 快照频率/性能优化。
- `org_context_repo._commit_content_branch`：运行在 `grape-org` 专用内容工作副本，
  不承载任务代码/gitdir/token，与任务 worktree 快照不是同一风险面，不纳入本次改动。

## Acceptance Criteria
- [x] 快照提交后分支历史不含 GIT_DIR 目录、`.grape-sess-*.tok`、`.grape/` 路径。
- [x] 构造含凭据模式文件（含 UTF-16 编码、>5MB 文本尾部）触发快照 → 提交中止
  （fail-closed）且返回命中明细。
- [x] 只读 gitdir 降级（真实 `.git` 指针文件 → 会话级 gitdir）场景快照暂存/提交仍可用。
- [x] linked-repo 自动提交入口（`agent.py` / `event_pipeline.py`）阻断时不 commit/push。
- [x] 文档含只读 gitdir 受支持提交路径与污染会话清理指引。
- [x] 新增回归用例；#2245/#3482 既有测试保持绿。
