# Issue #4913 实现方案

1. `src/kernel/a2a_context.py`：新增 `a2a_fingerprint`，对 payload 递归剔除
   时间戳/request_id/seq 等非语义字段并排序后摘要，跨时间窗稳定。
2. `src/api/a2a_dispatch_guard.py` + `src/domains/runtime/public`：新增
   `find_fingerprint_duplicate` 读口，命中合并为重试并返回 `dup_of`/`handoff_seq`；
   `append_guarded_a2a_event` 在同一锁段内复查。
3. `src/domains/runtime/routes/webhook.py`：`POST /api/a2a` 透传稳定指纹、
   `dup_of`/`handoff_seq`/`dedup_reason`。
4. `src/api/a2a_terminal_guard.py`：终态判定并入 Issue 原生 `state`，closed/终态
   集合对任意目标 agent 拒发，写 `issue_closed_terminal` 审计。
5. `src/domains/runtime/engine/run_identity.py` + 迁移 `202611270006`：run_id
   注册表（`run_id` 主键）原子占位，冲突重试耗尽抛 `RunIdConflictError`。
6. `src/kernel/time_utils.py`：新增 `utc_now_iso` / `canonical_attachments`；
   `utc_now_iso` 接入事件写入；`canonical_attachments` 接入 A2A 指纹语义摘要与
   事件详情读侧归一化，**不改写 `events.payload` 存量形状**（AC4 降级见 spec）。
7. 契约 `contracts/a2a_handoff_response.schema.json` 补 `dup_of`/`handoff_seq`/
   `dedup_reason`。
