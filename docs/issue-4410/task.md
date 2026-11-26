# Issue #4410 任务拆解

| # | 任务 | 产出 | 状态 |
|---|------|------|------|
| 1 | 需求文档 + 方案设计 | `docs/issue-4410/spec.md`、`plan.md`、`task.md` | done |
| 2 | repogit：preserve + rebase 对齐（复用/建树/闸门三处） | `repogit.align_diverged_worktree`、`_preserve_tip_ref`、`workspace.reuse_branch_aligned` | done |
| 3 | repogit：派发前预检（behind 阈值先对齐） | `repogit.precheck_baseline_alignment`、`workspace.precheck_aligned` | done |
| 4 | repogit：诊断日志补 expected tip sha / 生成时间 + `gate_blocked` 区分 | `WorkspaceBaselineError.expected_baseline_tip(_at)` | done |
| 5 | repogit：计数 `reuse_branch_aligned` / `diverged_preserved` / `baseline_escalated` | `repogit.workspace_metrics()` | done |
| 6 | service：同 Issue 连续同因失败升级（needs-human + im + 暂停重派 + 同 task 去抖） | `service._escalate_baseline_issue` | done |
| 7 | vcs：`add_issue_labels`（needs-human 可见） | `VcsApiClient.add_issue_labels` | done |
| 8 | 回归测试：新增 escalation 套件 + 更新旧的「分叉必阻断」契约用例 | `tests/runtime/test_issue_4410_baseline_escalation.py` 等 | done |
| 9 | 门禁：`pytest tests/runtime/...`、`make lint`、`scripts/check-arch.py` | CI 绿 | done |
| 10 | 自审查 + 建 PR + Issue 评论 + A2A QA | PR | done |

## 落地清单（对照验收）

| 验收项 | 实现位置 | 覆盖用例 |
|--------|----------|----------|
| 未推提交分叉 → 旧 tip 落 `refs/grape-preserved/`、HEAD 对齐基线、agent 正常启动 | `repogit.align_diverged_worktree`（复用后 + 闸门内两处调用） | `test_issue_2514_workspace_binding.py::test_diverged_head_self_heals_before_start`、`test_worktree_reuse_ahead_guard.py::test_coding_diverged_with_unpushed_commits_self_heals`、`test_repogit.py::TestDivergedSelfHeal` |
| 对齐成功有单测、冲突保留旧树有单测、`reuse_branch_aligned` 不再恒 0 | 同上 + `_metric_bump` | `test_diverged_rebase_conflict_raises_structured_error`、`test_coding_diverged_rebase_conflict_keeps_old_tree_and_blocks`、`test_repogit.py::test_align_preserves_old_tip_and_moves_head` |
| 同 Issue 连续 2 次同因失败 → needs-human 可见 + im 告警 + 暂停自动重派，同 task 去重 | `service._record_baseline_failure` / `_escalate_baseline_issue` | `test_issue_4410_baseline_escalation.py::TestBaselineEscalation`（5 例） |
| 预检生效、日志区分 `precheck_aligned` / `gate_blocked` | `repogit.precheck_baseline_alignment` / `_baseline_fail_or_warn` | `TestPrecheck`（5 例） |
| 失败日志含 expected 基线 tip sha 与生成时间 | `WorkspaceBaselineError(expected_baseline_tip(_at))` | `test_tip_sha_and_generated_at_in_failure_payload`、`test_baseline_error_carries_tip_fields_round_trip` |
| 既有测试通过 | — | `pytest tests/runtime`（全量）+ `make lint` + `scripts/check-arch.py` |