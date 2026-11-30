# Spec: Issue #5087 — 失败需求未进入「失败待处置」

> 目标分支：`weekly-mys`

## Objective
- #tasks 列表与详情的失败状态派生统一到 `issue.status`（单一事实源），失败终态进入
  「失败待处置」；重派恢复后回到「处理中」。
- 既有待处理/处理中/已完成等分组不回归。

## Background
- #4238 已落地 `FAILED_ISSUE_STATUS="failed"`、`_fail_event` 回写与前端 `mapStatusL`/
  `boardCols` 失败列。
- 残留问题：历史失败事件（如 #3943）发生在 #4238 上线前，`issue.status` 未回写；
  以及多节点全部收敛后最后失败回写被跳过/遗漏的残留，导致 `issue.status` 停在
  `processing`，列表失败列（`statuses=failed`）与详情都看不到失败终态。

## Scope
### In Scope
- 失败终态派生/存量回填：`issue.status ∈ {active, processing}` 且最新流水线事件为
  `failed` 且无 `ACTIVE_TASK_STATUSES` 节点 → 置 `failed`。
- sweeper 周期自愈，避免再次出现历史残留。

### Out of Scope
- 看板列布局、GitCode Issue 关闭同步（#5086）、重派流程本身的功能变更。

## Acceptance Criteria
- [x] 单节点失败：列表与详情均归入「失败待处置」。
- [x] 多节点链路仍有在跑节点时，列表/详情同为「处理中」（不提前置 failed）。
- [x] 重派恢复后，列表/详情回到「处理中」。
- [x] 历史样本（事件 failed、issue.status 仍 processing）经回填后一致显示失败。
- [x] 既有状态分组回归不变；新增测试覆盖派生/回填/恢复。
