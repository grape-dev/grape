# Issue #7846 — 任务拆解

- [x] `event_store`：新增同 Issue 最近已解析 base sha 查询；跳过 unresolved 快照。
- [x] `a2a_dispatch`：派发解析复用 Issue 作用域已回填 sha。
- [x] `webhook`：base sha resolve 出口同步复用 Issue 作用域快照。
- [x] `events`：复用既有的 `require_runtime_read`（worker 或 user_scope）鉴权；redispatch 放行 worker 自身会话事件并拒绝越权。
- [x] 契约副本与 docs/openapi 重派 scope 同步为 dual。
- [x] 新增回填复用 + worker 重派两条验收用例。
