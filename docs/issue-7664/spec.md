# Spec: Issue #7664 — 重派恢复任务复用同 Issue 承载 PR 时 pulls update 被 403 拒绝

> Target Branch: weekly-mys | base 604e924981 | 2026-12-25

## Objective
重派/恢复任务复用「同 issue_number + 同 head」既有承载 PR 时，`pulls update`（仅
title/body）的会话 token 归属校验放行；跨 Issue 或 head 不一致仍 403，并区分「非本任务
PR」与「token 权限不足」拒绝原因。

## Scope
### In Scope
- `_agent_pull_foreign_denial` 在任务绑定/权威关联未命中后，新增「PR 结构化关联 Issue
  与当前任务 Issue 相同且 head 指向该 Issue 任务分支」放行分支。
- 跨 Issue、同 Issue 但 head 不一致保持 403。
- 非本任务 PR 拒绝原因与文案显式区分于 token 权限不足。
- 单测覆盖放行、跨 Issue 拒绝、head 不一致拒绝与文案区分。

### Out of Scope
- 不放宽会话 token 字段白名单（仍仅 title/body）。
- 不改其他 PR 写接口的归属语义。
- 不改既有 PR 显式关联 Issue 的权威放行路径。

## Acceptance Criteria
- [x] 同 issue_number + 同 head 的既有承载 PR 执行 `pulls update` 成功（非 403）。
- [x] 跨 Issue 的 PR 执行 `pulls update` 仍返回 403。
- [x] 同 Issue 但 head 不一致的 PR 执行 `pulls update` 仍返回 403。
- [x] 403 文案能明确区分「非本任务 PR」与「token 权限不足」。
- [x] 相关现有测试通过，新增单测覆盖放行与拒绝两类场景。