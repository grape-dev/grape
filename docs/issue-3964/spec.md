# Spec: Issue #3964 A2A 重复派发未刷新 payload（旧 head/旧结论）

## 目标

A2A 派发服务端在真正下发 payload 之前，按被派发对象的实时状态刷新上下文：PR 当前
head 与最近一次审查/对话结论；对同一 Issue + Agent 的再次派发显式打标，避免下游
依据入队时冻结的旧 head/旧摘要重复实现。

## 行为

1. **重复派发判定**：同 Issue + 同目标 Agent 已有历史 `a2a_event`（任意终态）即为
   重复派发；首次派发保持原行为不动。
2. **派发前刷新**：读取 PR 实时 head 与最近一次 QA 审查结论，一律用刷新后的
   head 与最新结论重写 `payload.context`，禁止复用上一轮摘要片段。
3. **显式标记**：`payload.redispatch` 携带 `previous_event_seq` /
   `previous_head_sha` / `dispatched_at`；调用方冻结的上下文留在
   `redispatch.request_context` 仅供审计，不进入下发 context。
4. **降级**：实时 head 或最新审查结论读取失败时保留可用快照，写 `stale=true`
   与 `snapshot_at`，context 前置 stale 提示，禁止静默沿用旧值。
5. **契约**：`a2a_handoff.schema.json` 增加可选 `redispatch` / `stale` /
   `snapshot_at` / `refresh_head_sha` 字段。
6. **作用域**：仅覆盖派发链路（`run_a2a_dispatch`，webhook / events redispatch /
   队列 drain 三入口汇聚）。不改各 Agent skill 的业务判重，不处理 #3861 终态采样
   根因，head 读取口径与 #7397 保持一致。

## 验收

- [ ] 重复派发 payload 的 head 与派发时刻 PR 实际 head 一致。
- [ ] context 使用最近一次审查结论，不夹带上一轮旧摘要/旧 head。
- [ ] payload 携带 `redispatch` 三段标记，下游可据此跳过重复实现。
- [ ] 读取失败显式 `stale=true` + `snapshot_at`，不静默用旧值。
- [ ] 首次派发行为不变；同 run 重派（#3861）与正常派发回归通过。
- [ ] 现有测试通过；新增测试覆盖刷新、标记与降级。

## 范围外

- 不修改各 Agent skill 的判重流程。
- 不改 PR 合并/审查策略与终态采样链路。
- 不与 #7397 合并实现，仅对齐 head 读取口径。
