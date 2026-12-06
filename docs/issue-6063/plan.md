# Plan: Issue #6063 三层防线实现方案

## 改动点
| 文件 | 改动 |
|------|------|
| src/domains/runtime/engine/repogit.py | `_exclude_marker_in_git` 泛化为 `_exclude_in_git(issue_dir, *names, token="")`，旧名保留委托；`_write_askpass` 写脚本前登记 `.git-askpass.sh`/`.git-askpass-wrapper.sh`；新增 `_is_platform_asset_path` / `_names_all_platform_assets` / `stage_linked_worktree_changes`（add 后 `git reset` 剔除预暂存平台产物） |
| src/domains/runtime/engine/agent.py | worker `_submit_linked_repo_prs(task, env, main_repo_key="")`：调用共用 `stage_linked_worktree_changes`、PR body 主仓字段用 main_repo_key |
| src/domains/runtime/pipeline/event_pipeline.py | direct `_submit_direct_linked_prs`：调用共用 `stage_linked_worktree_changes`（主仓字段已是 repo_key 入参） |
| tests/runtime/test_issue_6063_platform_assets_no_pr.py | 新增用例（exclude 登记 / 判据 / helper 混合预暂存 / worker+direct 仅平台产物不建 PR / 混合预暂存不提交平台产物 / 真实改动 PR body 主仓 key） |
| .github/workflows/lint.yml | 登记上述新增回归套件的 pytest step（显式清单制） |

## 关键决策
- 三层而非单层：旧 worktree 可能无 exclude（防线 1 失效）、用户/引擎裸 add 可能绕过 pathspec（防线 2 失效），
  提交前判空兜底（防线 3）。
- `git add -A` 的 `:(exclude)` 只挡新增暂存，不移除已在 index 的条目 → helper 在 add 后对平台产物路径
  `git reset -q --` 剔除，防混合预暂存把 `.git-askpass*` / `.grape-*` 混入真实改动 commit。
- 平台产物判据复用 `_PLATFORM_ASSET_NAMES` / `_PLATFORM_ASSET_PREFIXES`，路径按首段判据，覆盖 `.skills/x` 等子目录。
- 主仓字段来源：worker 原误用 `_rk`（关联仓），改为真实主仓 repo_key，与 direct 一致。

## 风险
- 已跟踪 askpass 的仓 exclude 不生效 → Out of Scope，另单 `git rm --cached`。
- 双通道分叉 → worker/direct 各自新增回归断言。
- worktree/readonly 边界（#3482/#2245）→ 改动前跑既有回归，确认全绿。
