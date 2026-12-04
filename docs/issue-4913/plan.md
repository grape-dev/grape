# Issue #4913 实现方案

单一实现原则：A2A 派发指纹去重/台账/closed 门禁一律复用基线 Issue #4909 的
`src/api/a2a_dispatch_idempotency.py`，本 Issue 只在其上增强，不新增平行副本。

1. `src/api/a2a_dispatch_idempotency.py`：指纹窗口默认改为 1800s（跨 120s 仍合并
   同一语义派发），`canonical_payload` 对 `attachments` 走 `canonical_attachments`
   （附件顺序不改变生产指纹）；closed 门禁状态集合扩至 done/cancelled/completed，
   统一 reason=`issue_closed`。
2. `src/domains/runtime/routes/webhook.py`：`POST /api/a2a` 复用命中透传
   `dup_of`/`handoff_seq`/`dedup_reason`，skip 审计 detail 可按 dup_of 检索。
3. `src/domains/runtime/engine/run_identity.py` + 迁移 `202611280004`：run_id
   注册表（`run_id` 主键）原子占位，冲突重试耗尽抛 `RunIdConflictError`；
   `start_takeover` claim 传 `strict=True` 并映射 `run_id_conflict`/`RUN_ID_CONFLICT`。
4. `src/kernel/time_utils.py`：新增 `utc_now_iso` / `canonical_attachments`；
   `utc_now_iso` 接入事件写入；`canonical_attachments` 接入生产指纹语义摘要与
   事件详情读侧归一化，**不改写 `events.payload` 存量形状**（AC4 降级见 spec）。
5. 契约 `contracts/a2a_handoff_response.schema.json` 补 `dup_of`/`handoff_seq`/
   `dedup_reason`。