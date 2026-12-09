# Spec: Issue #5241 — PR 优化场景 worktree 预置检出对齐 PR head

## 背景

PR 优化场景（场景 B）承接 PR 时，服务端预置的工位分支 `feat/issue-N-pr-P`
从 `origin/<基线>`（如 `origin/main`）创建，而 PR head 是另一个分支
（如 `feat/issue-3`）。Agent 按 runbook Step 0 直读只能看到基线旧内容，需手工
`git checkout` 才能读取待修改文件，影响 PR 优化/审查读取正确性。

## 目标

- coding 承接 PR 优化（`pr_number` 存在）时，预置工位检出内容与 PR head 一致。
- 保留独立 `feat/issue-N-pr-P` 分支，但其基准为 PR head tip、tracking 为
  `origin/<PR head ref>`，不再指向 `origin/main`。
- worktree 标记记录 `pr_head_ref` / `pr_head_sha` / 核验结论，供 Agent Step 0 校验。
- PR head 缺失/远端分支不存在时**显式告警降级**，不静默回退基线。
- 非 PR（issue）工作流（`pr_number` 为空）基线行为不变。

## 验收

- [x] PR 优化场景承接 open PR：worktree HEAD sha == PR head sha，无需手工 checkout
      即可读取 PR 变更文件。
- [x] 独立 `-pr-N` 分支基于 PR head tip，tracking `origin/<PR head ref>`。
- [x] worktree 标记可见 PR head（ref + sha + head_check）。
- [x] 本地 HEAD != PR head 时标记给出告警/切换指引（`pr_head_hint`）。
- [x] 非 PR 工作流基线行为回归不变。
- [x] 现有测试通过，新增 PR head 检出/建分支/tracking/降级告警用例。

## 非目标

- 关联仓（`strict_delivery=False`）不套用主仓被审 PR head。
- QA（inspector）已有独立交付 sha 对齐链路，不改动。
- 前端/控制台展示不改动。