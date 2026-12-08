# Plan: Issue #5480

## 方案
1. `src/api/a2a_dispatch_idempotency.py`：复用现有 fingerprint 台账
   `grape_t_a2a_dispatch_fingerprint`，新增**独立命名空间** `cmtdisp:`（禁止复用 `a2afp:`）：
   - `resolve_comment_dispatch_scope`：评论对象 id 优先，缺失回退 `sha256(正文)`。
   - `compute_comment_dispatch_fingerprint(repo, issue, comment_id, agent, body)`。
   - claim / bind / release / record_skip 包装（沿用台账的终态判定：failed/cancelled/
     timeout 不在 `_HIT_STATUSES`，自然允许立即重派；窗口过期经条件 UPDATE 重占）。
2. `src/domains/runtime/pipeline/event_pipeline.py`：在接管守门之后、既有 #4088 守卫之前
   接入评论派发语义闸门；命中即 `mark_comment_dispatch_skipped` + `event_skipped`
   留痕并短路，不建任务段。
3. `src/domains/runtime/event_store.py`：既有 #4088 `grape_t_comment_dispatch_guard`
   守卫补「失败态可重派」——命中行绑定事件为 failed/cancelled/timeout（或事件已不存在）
   时原子回收后重新抢占，避免新闸门放行后被旧守卫再次拦截。
4. 串行兜底：评论事件统一入队，`issue_session_id` 相同的 QA 任务由
   `service._session_serial_guard_sql` 串行认领（既有能力，不改动）。

## 测试
- `tests/runtime/test_issue_5480_comment_dispatch_dedup.py`
  - 同评论不同 seq 重投 → 仅一次派发；再投命中 `duplicate_comment_dispatch` 留痕。
  - 不同评论 id 互不影响。
  - 评论 id 缺失 → 正文 sha256 去重；不同正文不受影响。
  - failed/cancelled/timeout 事件后立即重派成功；窗口过期可重派。
  - 并发同键仅一路 claim 成功。
- 回归：`tests/runtime/test_issue_4088_comment_dispatch_idempotency.py`。