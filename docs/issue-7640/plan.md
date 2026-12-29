# Issue #7640 — a2a status 与 handoff 409 同源方案

## 问题
`a2a handoff` 命中跨通道在途执行时返回 409 + `existing_seq`，该 seq 来自 dispatch 层
（阶段守卫/在途事件，可能是 `issue_updated` 等非 a2a 事件）。`a2a status` 只查询
`event_type='a2a_event'`，两处视图因此漂移：调用方无法按 409 的 `existing_seq` 在
status 中命中既有执行，也无法判断它是否已读取最新 PR head。

## 方案
1. `src/domains/runtime/a2a_aggregate.py`：新增 dispatch 在途记录聚合
   `dispatch_inflight_records` / `dispatch_inflight_record_by_seq`，从阶段守卫与
   非 a2a 在途事件还原 `seq`/目标 agent/状态/创建时间/`event_type`/`observed_head_sha`，
   条目与 a2a status events 同构。
2. `src/domains/runtime/routes/webhook.py`：status 在 Issue 维度并入在途记录并按 seq
   去重排序；event 维度未命中 a2a 事件时按 seq 回退到在途记录。a2a 事件条目同样透出
   `observed_head_sha`。
3. 409：`_a2a_guard_skip_response` 附既有执行的 `observed_head_sha`（顶层 + detail）。
4. `src/kernel/sha_snapshot.py`：`observed_head_sha_from_payload` 作为 head 取值单一
   实现，`src/api/qa_gate.py` 复用，消除字段口径漂移。
5. 契约与文档：`contracts/a2a_handoff_response.schema.json`、`docs/openapi/12-a2a.md`
   补 `observed_head_sha` / `dispatch_inflight`。

## 边界
- 不改 handoff 去重/幂等判定本身，只补状态视图与 409 响应字段。
- 仅新增字段，既有字段语义与 HTTP 码保持。