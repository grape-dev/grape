# Tasks: Issue #6038

- [x] `repogit.ensure_issue_worktree` 增加 `author_pr_head` 与 author PR 对齐实现
- [x] `_align_author_pr_delivery` / `_align_author_worktree_to_sha`（head.sha 校验 + fail-closed）
- [x] author PR 工位跳过基线预检/rebase/基线闸门
- [x] direct / worker / requeue preflight 传 `GRAPE_REVIEW_HEAD_SHA/REF` + `author_pr_head`
- [x] 新增 tests/runtime 回归用例
- [x] `make lint`、`scripts/check-arch.py`、runtime 回归用例通过
- [ ] coding 技能 runbook 场景 B Step 0 兜底步骤（技能仓发布侧维护）
