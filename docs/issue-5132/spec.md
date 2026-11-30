# Spec: Issue #5132 — 同一 PR head 未变更时被重复触发 QA 复审

> Target branch: `weekly-mys` | Developability: ready

## Objective

在 QA 事件派发前置链路（`/api/a2a` 派发入口、进入 DispatchHandler 之前）增加
「同 (PR, head_sha) + 下游 coding 运行状态」去重/合并门禁，并暴露可查询的幂等跳过标记。

## Scope

### In Scope
- 复用 events 表 a2a_event payload 作为状态源（与 #4909 指纹幂等 / #5034 head 门禁同源）。
- 同 head 已完成复审 → 幂等跳过，不重复产出审查报告、不重复 A2A。
- 下游 coding running/queued → 合并/延迟本次复审。
- head 变更 → 放行；显式复审（`force=true`）→ 放行。
- 状态查询/解析异常 → fail-open 放行并告警。
- 事件 payload / 跳过响应暴露门禁标记（action / reason / head / seq）。

### Out of Scope
- 不修改 QA 审查报告内容与格式。
- 不改动 coding 交付验证逻辑（#4440）。
- 不承担 #5119 / PR #2633 的「同 Issue 同阶段跨通道派发互斥」职责。

## Acceptance Criteria
- [x] 同 PR head 未变更重复 a2a_event → 跳过复审。
- [x] 下游 coding running/queued → 合并/延迟。
- [x] 幂等跳过标记可查询、原因可追溯。
- [x] `force=true` 显式复审强制放行。
- [x] 现有测试通过；新增四类门禁场景测试。