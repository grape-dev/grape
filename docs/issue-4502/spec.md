# Spec: Issue #4502 — scenes detail 与 a2a handoff 场景解析口径统一

> 目标基线：weekly-mys | 来源：issue agent 已发布 Spec（Issue 评论 id 204350769）

## Objective
- 会话级 token 下 `GET /api/scenes/{scene_id}`（CLI `grape scenes detail`）支持按 Issue
  绑定场景解析（接受 issue 上下文），返回该 Issue 的场景与激活节点。
- 无法解析时返回可区分的错误（无场景绑定 / 无权访问 / 场景不存在），不再只有裸 404，
  并在响应中标注替代途径（`issues detail` 的 `pipeline.segments`）。
- `scenes detail` 的 `nodes` / `valid_targets` 与 `a2a handoff` 判定集合同源一致
  （含 409 报文 nodes）；409 行为保持不变。

## Scope
### In Scope
- `scenes detail` 新增可选 `issue_number` 查询参数（接受 `4502` / `#4502`），
  按 Issue 绑定场景解析；`scene_id=auto|current|issue` 可直接取 Issue 生效场景。
- 三类失败可区分：`scene_not_found`(404) / `scene_no_binding`(409) /
  `scene_forbidden`(403)，统一携带 `alternative` 替代途径。
- 保留既有 `scene_id` 直查语义：直查命中优先，不被 Issue 上下文改写。

### Out of Scope
- grape-skills 仓 runbook 文案调整。
- a2a handoff 派发逻辑重构（仅保证 nodes/valid_targets 同源，409 不变）。
- 场景配置前端界面。

## Acceptance Criteria
- [x] 会话 token + Issue 绑定场景调 `scenes detail` → 200，nodes 与 a2a handoff 一致。
- [x] 无绑定 / 无权 / 不存在三类失败可区分（非裸 404），带替代途径。
- [x] `scenes detail --scene_id <不存在场景>` 返回可区分 `scene_not_found` + 替代途径。
- [x] 既有 scene_id 直查语义保留；409 行为与报文不变。
- [x] 新增回归覆盖正例 + 三类失败分支；既有测试通过。