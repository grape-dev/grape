# Spec: Issue #6986（复用已发布 Spec）

本单复用 Issue #6986 评论 210541007 发布的 Spec（Developability: ready），不重复设计。
开发期需求口径以该 Spec 的 Objective / Scope / Technical Approach / Acceptance Criteria
为准，摘要见下。

## Objective
仅持有 mgmt（8081）基址的调用方发起 `POST /api/pipeline/handoff` 时不再收到裸 405：
mgmt 反向代理到承载该能力的 event 进程并回传结果；代理不可用时返回结构化信封
（`available_endpoint` / `retry_hint` / `reason`），调用方可编程改道。

## In Scope
- `src/api/grape_server.py` mgmt 侧该 POST 处理改为反代 event。
- 代理失败的结构化信封与 `/api/a2a` handoff 错误信封统一构造，口径对齐
  `cross_channel_active` 的 `queue:true` 可恢复提示。
- 路由契约探针与测试（代理成功 / 代理失败两条路径）。

## Out of Scope
- 不改变 handoff 业务语义、派发规则与 event 侧核心逻辑。
- 不重构 nginx 之外的网关拓扑，不处理 #3321 / #1848 其它历史分支。

## Acceptance Criteria
见原 Spec 五项：代理可用返回 event 结果且无裸 405；代理失败返回稳定端点字段；
`/api/a2a` 与 pipeline handoff 信封字段一致；探针断言更新并通过；新增覆盖
代理成功与失败两条路径的测试。