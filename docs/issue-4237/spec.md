# Spec: Issue #4237 — 个人组织下打开需求详情会发无效组织派发请求并回 400

> Baseline: `weekly-mys`（跨流水线基线审计修正，见 Issue 评论 203647194）

## Objective
前端在个人组织（is_personal）上下文打开需求详情时短路组织派发请求，不再下发
`GET /orgs/{id}/dispatches`（含 `dispatches/{id}`），消除必现 400 `INVALID_ORG_CONTEXT`；
个人空间派发区块展示静态说明，替代依赖 400 的 UI 兜底。

## Success Criteria
- 个人组织无 `/orgs/*/dispatches` 请求且无 400。
- 团队组织回归正常（派发信息照常展示）。
- 组织切换（个人↔团队）行为随之切换。
- 现有测试通过；新增测试覆盖短路与静态说明渲染。
