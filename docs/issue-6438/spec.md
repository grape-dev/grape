# Spec: Issue #6438 — pipeline handoff 服务端路由与跨场景交办

> Target Branch: `weekly-mys`
> Developability: ready

## Objective
- `grape pipeline handoff`（`POST /api/pipeline/handoff`）跨场景交办不再因落到 mgmt 进程而恒返回裸 405：请求由 event 进程承载，与 `POST /api/a2a` 等价（透传 `target_scene_id` / `target_node` / `carried_context`）。
- mgmt 命中该 POST 时返回结构化、可直接改道的 a2a 指引（字段名 + 可复制样例），而非一段裸 405 文本。
- 修正 mgmt live `/openapi.json` 缺少 `pipeline_handoff` 的契约缺口：`grape refresh` 读取 live 契约，缺该操作会让 CLI 命令面与静态落盘契约不一致。

## Scope
### In Scope
- mgmt `POST /api/pipeline/handoff` 兜底响应结构化（error_code / 字段名 / 样例 / 替代入口）。
- 统一 event 侧 400/409 错误信封与 mgmt 侧 405 重定向的可复制样例（单点常量，含 `carried_context`）。
- live 契约补齐 `pipeline_handoff`（侧进程契约前缀并入白名单）。
- 集成测试覆盖：event 真实挂载、等价 a2a 透传、mgmt 可执行重定向、live 契约对齐。

### Out of Scope
- `a2a handoff` 的派发/扇出/守卫逻辑变更。
- labels 逗号串/数组问题（#5324 单独跟踪）。
- nginx 网关模板变更（#4922 已把 `location = /api/pipeline/handoff` 指向 event）。

## Technical Approach
1. event 进程 `webhook.router` 的 `pipeline_handoff_endpoint` 已委托 `a2a_endpoint`，保持单一实现；新增测试锁定目标字段与 `carried_context` 原样透传。
2. mgmt 兜底 `_pipeline_handoff_mgmt_hint` 复用内核 `build_mgmt_pipeline_handoff_redirect()`，返回 405 + `error_code=A2A_PIPELINE_HANDOFF_NOT_ROUTED` + `missing_fields` + `example` + `alternative`。
3. `SIDE_PROCESS_CONTRACT_GROUPS` 增加 `("/api/pipeline", "event", webhook)`，让 mgmt `custom_openapi` 合并 event 的 `pipeline_handoff`，与静态合并契约一致。

## Acceptance Criteria
- [ ] event 进程真实挂载 `POST /api/pipeline/handoff`，并把 `target_scene_id`/`target_node`/`carried_context` 原样交给 a2a。
- [ ] mgmt 命中返回含字段名与样例的可执行 a2a 指引（保留 405 语义）。
- [ ] mgmt live `/openapi.json` 含 `pipeline_handoff`（`operationId`、security 正确）。
- [ ] 新增集成测试通过；相关既有测试不回归。
- [ ] 基于 `weekly-mys`，PR 目标 `weekly-mys`。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 侧进程白名单并组影响 live 契约端点数 | Low | 只新增既有静态契约已含的 `pipeline_handoff`；生产门禁以静态合并契约为准 |
| mgmt 兜底与 event 样例两处漂移 | Low | 样例收敛到 `src/kernel/a2a_handoff_hint.py` 单点常量 |