# Spec: 关联仓自动提交不得把平台 .git-askpass.sh 当改动建空 PR（Issue #6063）

> 来源：Issue #6063（P1 bug）｜目标分支 weekly-mys｜2026-12-05

## Objective
消除配置 `linked_repos` 的场景在任务收尾时把平台自产物 `.git-askpass.sh` 当作业务改动、
在关联仓自动提交并创建空 PR 的行为（#5978 → 关联仓 PR #11 实证，已复发 4 次）。

## Scope
- In: `_exclude_in_git` 泛化 + `_write_askpass` 落盘即登记 info/exclude；worker / direct 两处
  `git add -A` 带 `:(exclude).git-askpass*`、`:(exclude).grape-*`；暂存清单全平台产物判 no-change skip；
  `_submit_linked_repo_prs` 主仓 repo_key 入参，PR body 口径与 direct 一致；新增「仅平台产物不建 PR」用例。
- Out: 已跟踪 askpass 历史仓的一次性 `git rm --cached` 清理；`_write_askpass` 迁出 worktree 的评估。

## 技术方案（三层防线）
1. `repogit._exclude_in_git(issue_dir, *names)`：登记 worktree `info/exclude`（status/add -A 不可见）。
2. `repogit.stage_linked_worktree_changes(wt_dir)`（worker/direct 共用）：`git add -A` 的
   `:(exclude)` pathspec 由 `_PLATFORM_ASSET_PREFIXES` 派生；add 后把已在 index 的平台产物
   `git reset -q` 剔除，防混合预暂存混入真实改动 commit。
3. staged 清单（剔除平台产物后）非空才 commit；全为平台产物 → 判 no changes，日志记 no-change skip。

## Acceptance Criteria
- [x] 仅 askpass 的 linked worktree：不产生 commit/PR，日志含 no-change skip
- [x] 真实改动的关联仓 PR 文件清单不含 `.git-askpass*` / `.grape-*`（含混合预暂存）
- [x] `_write_askpass` 后 `status --porcelain` 与 `add -A` 均看不到 askpass
- [x] PR body 主仓字段 = 主仓 repo_key（worker/direct 一致）
- [x] 新增用例已登记 `.github/workflows/lint.yml`；test_repogit / test_issue_3482_workspace_order / test_issue_2245_git_writable 回归绿
