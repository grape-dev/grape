# Task: Issue #5241 — PR 优化场景 worktree 预置检出对齐 PR head

- [x] T1 `ensure_issue_worktree` 识别 PR head 检出模式（作者类 + pr_number +
      strict_delivery），解析/拉取 PR head sha。
- [x] T2 `feat/issue-N-pr-P` 分支基于 PR head tip 创建，并 tracking
      `origin/<PR head ref>`。
- [x] T3 复用工位时对齐到最新 PR head（先 preserved ref 再 reset）。
- [x] T4 跳过 PR head 模式的基线预检/基线闸门，避免 rebase 回基线。
- [x] T5 worktree 标记落 `pr_head_ref/pr_head_sha/pr_head_available/pr_head_head_check/
      pr_head_hint`；新增 `read_workspace_pr_head`。
- [x] T6 worker/direct/scheduler 透传 PR head 并回填任务 env。
- [x] T7 PR head 缺失/拉取失败时显式降级告警（`degraded_unresolved` + hint）。
- [x] T8 新增 `tests/runtime/test_issue_5241_pr_head_checkout.py`，并回归
      worktree/repogit 相关测试。
- [ ] T9（协同，跨仓）coding/qa runbook Step 0 消费 `pr_head_*` / `GRAPE_PR_HEAD_*`
      做本地 HEAD 兜底校验（grape-skills 侧配套）。