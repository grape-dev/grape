# Spec: Issue #6873 — worktree 预置分支名与 PR head 不一致，直推新建游离分支且 PR 不更新

> Target Branch: weekly-mys | base 605100679e | 2026-12-15

## Objective
让 PR 优化会话预置 worktree 的本地分支名等于被审 PR 的真实 head ref
（`GRAPE_PR_HEAD_REF`），使 Agent 直接 `git push` 当前分支即可写回 PR head，
不再在远端新建 `feat/issue-N-pr-P` 游离分支、PR head 停在旧提交。

## Scope
### In Scope
- PR 优化（author= coding，带 pr_number）物化工位时，本地分支名对齐 PR head ref，
  去掉 `-pr-<N>` 派生后缀；会话隔离由 PR 维度独立 worktree 目录承担。
- 派发卡片显式携带 `pr_head_ref`，并给出「本地分支名≠该 ref 时用 `HEAD:<ref>` 推送」
  的一致性核对指引。
- 终端回收（`remove_issue_worktree_if_pushed`）按工位真实分支核对推送状态，
  避免把已推送提交误判为未推送。

### Out of Scope
- `grape git push` 本身的 refspec 兜底、`pushed <sha> -> <ref>` 输出与
  non-fast-forward / refspec 不匹配区分：`grape git` 是对原生 git 的透传，
  实现位于独立仓库 `grape-dev/grape-cli`，不在本仓。本仓改动使正常场景下
  分支名已一致，直接 push 即写回 PR head；CLI 侧兜底为配套变更。
- PR 合并/分支保护逻辑；历史遗留游离分支的批量清理。

## Acceptance Criteria
- [ ] PR 优化工位分支名等于 `GRAPE_PR_HEAD_REF`，直接 push 不新建游离分支，PR head 前进。
- [ ] 派发卡片携带 `pr_head_ref` 与一致性核对指引。
- [ ] 工位回收按真实分支判定推送状态，不误判、不误归档已推送提交。
- [ ] 所有现有测试通过；新增测试覆盖分支同名化、直推回写与卡片字段。