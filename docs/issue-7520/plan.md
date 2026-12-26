# Plan: Issue #7520

1. `src/domains/runtime/a2a_event_identity.py`：增加事件身份快照读取、跨流水线冲突判定与跨场景待终态事件查询（running/dispatched/queued，同 issue+agent）。
2. `src/domains/runtime/event_store.py` / `src/api/a2a_dispatch_guard.py`：阶段守卫持有者补 `scene_id`，供冲突来源流水线判定。
3. `src/domains/runtime/routes/webhook.py`：
   - 回执组装补 `existing_state` / `existing_scene_id` / `queued` 与结构化建议。
   - `_cross_pipeline_handoff` 对跨流水线前序非终态同 issue+agent 事件落 `queued` 行并返回排队回执；同目标场景重复仍拦截并回结构化字段。
4. `src/domains/runtime/a2a_dispatch.py`：正常派发入口的活跃去重与跨通道阶段守卫冲突中，跨场景前序事件自动入队（默认排队），同场景冲突保持既有拒绝语义；回执带结构化字段。
5. `contracts/a2a_handoff*.schema.json`、`docs/openapi/12-a2a.md`、`help/api/12-a2a.md`：登记新增回执字段与跨流水线默认排队语义。
6. `tests/runtime/test_issue_7520_cross_pipeline_pending_queue.py`：端到端覆盖跨流水线排队、终态自动派发、同流水线重复 409 与显式目标场景排队。
