# Spec: Issue #5148 — A2A 新建交接事件即时查询的假 unknown/warning

## 目标
`POST /api/a2a` 成功派发新建交接事件后，响应必须让调用方（CLI/Agent）直接得到该事件的可判定状态，不再依赖「创建后立即查 `/api/a2a/status`」这一读写最终一致窗口，从而消除必现的 `downstream.status=unknown` + `warning='event not found via /api/a2a/status yet'` 假警告与重复交接。

## 现状与根因
- 常规场内派发走 `_augment_a2a_dispatch_response`，成功响应带 `event`（seq/status/agent/issue_id），调用方无需回查状态。
- 跨流水线派发（`_cross_pipeline_handoff`，本次反馈 `cross_pipeline=true`）成功响应只回显 `status/seq/agent/scene/cross_pipeline/handoff_result/source_seq`，缺 `event`。
- CLI 的 `_validate_a2a_result` 在响应无 `event` 时走 `_a2a_verify_dispatch`：创世后立即 `GET /api/a2a/status`。新建事件在并发/多进程读路径上尚未收敛 → 未命中 → `downstream=unknown` + 假 warning；只读响应的 Agent 可能误判失败并重发。

## 范围
### In Scope
- 跨流水线派发成功响应补齐与常规派发同口径的 `event` 字段。
- 回归测试覆盖：新建即时响应可判定、延迟后状态查询命中、真实不存在 seq 仍判为未命中。

### Out of Scope
- 不改 A2A 交接协议语义、事件字段结构、幂等/去重规则。
- 不改 `GET /api/a2a/status` 的查询维度与鉴权口径。
- 不处理 `downstream_running` 缺指引类问题（不同根因）。

## 验收标准
- [ ] 跨流水线成功响应携带 `event.seq == seq`、`event.status == running`、`event.agent/issue_id` 与请求一致。
- [ ] 新建事件在稍后按 seq 查询 `/api/a2a/status` 时 `found=true`。
- [ ] 真实不存在的 seq 仍返回 `found=false`，不被新逻辑吞掉。
- [ ] 现有 A2A 响应契约测试（handoff_result/source_seq）保持通过。