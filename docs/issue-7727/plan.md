# Implementation Plan: Issue #7727 — A2A handoff 判重维度拆分

## Overview
跨流水线 handoff 原判重调用 `_has_active_a2a_event(repo, issue, "", scene_id=target_scene)`，在目标场景与当前场景一致时，任意活跃事件（如发起方 vod 节点自身）都会被当成重复证据，且判重不区分目标 agent、不校验 source_seq / idempotency_key，`duplicate_handoff` 也缺少诊断字段。本方案把查重改为基于 events 表真实历史的 issue + 目标 agent 维度，并用 source_event_seq / idempotency_key 扩展终态匹配。

## Architecture Decisions
- 路由字段 `target_scene_id` / `target_node` 只用于解析目标；目标节点解析为 `agent_type` 参与真实事件查询，场景字段不单独作为重复证据。保留 #7406 同源扇出到不同目标场景的放行语义。
- 终态事件仅在相同 source_event_seq / idempotency_key 下拦截，保持 #587 终态不阻断新一轮的语义。
- `force=true` 越过重复判定门禁，并按 #2248 派生重派轮次幂等键避免唯一索引冲突。
- 跨流水线事件落库时写入 `idempotency_key`（列 + payload），使幂等重放可查询。
- 诊断字段同时进入 `detail`/`details` 与顶层响应，`existing_seq`/`existing_agent`/`checked_dimensions` 命名与 spec 对齐。

## Task List
- [x] Task 1: 新增 `_find_duplicate_handoff_event`，按 issue + target_agent（+ source_seq/idempotency_key）查询真实事件；修正 `_has_active_a2a_event` scene 分支在提供 agent 时按 agent 过滤。
  - Acceptance: 不同 agent 的活跃事件不误报；同 agent 在途/同幂等键事件命中。
  - Verify: 回归测试。
  - Files: `src/domains/runtime/routes/webhook.py`
- [x] Task 2: `_cross_pipeline_handoff` 接入新判重，force 越过，幂等键落库与并发撞键处理，返回诊断字段。
  - Acceptance: 首次同景交办成功；重复返回诊断；force 重派成功。
  - Verify: 回归测试。
  - Files: `src/domains/runtime/routes/webhook.py`
- [x] Task 3: a2a 入口透传 idempotency_key 并把诊断字段带出到响应；契约定稿。
  - Acceptance: HTTP 响应 detail/details/顶层含诊断字段。
  - Verify: 端点/契约相关测试。
  - Files: `src/domains/runtime/a2a_dispatch.py`, `contracts/a2a_handoff_response.schema.json`
- [x] Task 4: 回归测试覆盖同场景首个交办、跨 agent 不误报、真实重复、幂等键、force 与诊断字段。
  - Acceptance: 正反例全部通过。
  - Verify: pytest 相关套件。
  - Files: `tests/runtime/test_issue_7727_handoff_dedup.py`, `tests/runtime/test_issue_729_duplicate_a2a_refs.py`