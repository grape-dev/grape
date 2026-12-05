# Task: Issue #6063 实现拆解

- [x] T1 读 Issue/Spec + 定位 `_exclude_marker_in_git` / `_write_askpass` / 双通道 `add -A` / `_submit_linked_repo_prs`
- [x] T2 需求文档 docs/issue-6063/spec.md
- [x] T3 方案设计 docs/issue-6063/plan.md
- [x] T4 防线 1：`_exclude_in_git` 泛化 + `_write_askpass` 登记 info/exclude
- [x] T5 防线 2：`repogit.stage_linked_worktree_changes` 双通道共用（pathspec 由 `_PLATFORM_ASSET_PREFIXES` 派生）
- [x] T6 防线 3：剔除预暂存平台产物后判空 → no-change skip（日志）；混合预暂存不提交平台产物
- [x] T7 worker PR body 主仓 repo_key 入参，双通道统一
- [x] T8 新增 tests/runtime/test_issue_6063_platform_assets_no_pr.py（exclude/判据/预暂存混合/双通道，全绿）
- [x] T9 回归 test_repogit / test_issue_3482_workspace_order / test_issue_2245_git_writable（70 passed）
- [x] T10 新增回归套件登记 .github/workflows/lint.yml（显式清单制）
- [ ] T11 自审查 + pre-pr 检查 → commit → push → PR（base=weekly-mys）→ PR 评论 → A2A QA
