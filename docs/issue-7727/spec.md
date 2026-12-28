# Spec: Issue #7727 — A2A handoff 判重维度与路由字段解耦

## Objective
- 修正跨流水线 A2A handoff 的重复派发判定：`payload.target_scene_id` / `payload.target_node` 只作为目标解析输入，不再单独构成「已有同目标事件」的证据。
- 判重基于真实历史 `a2a_event`：按 issue + 目标 agent，结合 `source_event_seq` / 显式 `idempotency_key` 查重；在途事件与同幂等维度的已完成事件才拦截。
- `duplicate_handoff` 返回 `existing_seq` / `existing_agent` / `checked_dimensions`，调用方可核验判重依据。

## Scope
### In Scope
- `src/domains/runtime/routes/webhook.py`：handoff 判重 helper、跨流水线 handoff 判重与幂等键落库、错误体诊断字段。
- `src/domains/runtime/a2a_dispatch.py`：透传真实 `idempotency_key` 与 `duplicate_handoff` 诊断字段。
- `contracts/a2a_handoff_response.schema.json`：补充诊断字段契约。
- 正反例回归测试。

### Out of Scope
- 不修改目标场景/目标节点解析规则。
- 不修改 Issue 关闭/任务取消等状态门禁语义。
- 不涉及前端展示与运行域其它派发/重派/超时逻辑。

## Acceptance Criteria
- [ ] 同场景目标且无同 issue + 目标 agent 的真实历史事件时，首次交办成功派发。
- [ ] 同 issue + 目标 agent 已有在途事件，或与已有事件同 `source_event_seq` / `idempotency_key` 时，判定 `duplicate_handoff`。
- [ ] `force=true` 越过重复门禁重派并保留审计/幂等键语义；显式幂等键可被识别与复用。
- [ ] `duplicate_handoff` 响应含 `existing_seq`、`existing_agent`、`checked_dimensions`（detail/details 与顶层诊断）。
- [ ] 现有相关测试通过，新增回归覆盖正反例。

## Cheat Sheet
- 测试：`python3 -m pytest tests/runtime/test_issue_7727_handoff_dedup.py -q`
- 相关回归：`tests/runtime/test_issue_329_cross_pipeline.py`、`test_issue_729_duplicate_a2a_refs.py`、`test_issue_337_list_handoff.py`、`test_issue_6892_handoff_inflight_close.py`、`test_issue_7406_source_dispatch_scene.py`

## Open Questions
- 无。