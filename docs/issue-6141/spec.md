# Issue #6141 Spec — 发布子单（sre）在 PR 合并自动关单后被拦

## 目标
PR 合入 main 触发平台「合入即关单」后，sre 发布任务仍能推进，不再被 `issue_closed` 拦截。

## 现状
- PR 合入时平台按 `Closes #<n>` / 自动关闭登记先关单，Issue 被收口到 `completed/issue_closed`（或 `pending_review` 且 `owner_agent=issue_closed`）。
- 同一 merge 事件内 sre 发布任务的推进条件为 `stage == "qa"`（`event_pipeline` 阶段推进块）。
- 结单侧先于发布侧收口后，`stage` 已不是 `qa`，推进条件不再满足，发布任务停滞并呈现 `issue_closed` 拦截。

## 范围（方案 A，改动最小）
- sre 阶段推进条件由 `stage == "qa"` 放宽为「阶段未到 sre 且 Issue 未被标记为已发布」，覆盖 Issue 已被自动关单的形态。
- `pull_request_merged` 在「自动关单收口 + 未发布」形态仍路由到 sre。
- 约束结单侧与发布侧顺序：已自动关单的形态可继续发布；已到 sre/done 或已完成发布则幂等跳过，不重复推进。
- A2A 生命周期门禁对「合入自动关单且发布未落盘」的 sre 交办定向放行。

## 非目标
- 方案 B（关单前发布落盘闸门 / completed 改 pending_review）。
- 代码质量闸门、自动合并、自动关单逻辑本身。
- #544 合并后默认派发 sre 的范围调整。

## 验收
- PR 合入并自动关单后，sre 发布任务仍能推进，不再 `issue_closed` 拦截。
- 质量闸门 rc=0、自动合并、自动关单等既有行为不变。
- 未合入 PR / 未关闭 Issue 走原逻辑（回归）。
- 现有测试通过，新增测试覆盖新形态与幂等（已完成发布不重复推进）。