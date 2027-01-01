# Issue #7846 — 方案设计

## 实现路径
1. `src/domains/runtime/event_store.py`
   - 新增 `latest_resolved_issue_base_sha(repo_key, issue_ref, exclude_seq, target_ref)`：按 `issue_id_candidates`
     查同 Issue 最近一条 `a2a_event`，仅复用 `target_base_sha` 非空、未标 unresolved 且与 `target_ref` 同分支的快照字段（`target_ref` 为空时拒绝复用）。
2. `src/domains/runtime/a2a_dispatch.py`
   - `apply_a2a_sha_authority` 在本地 payload/持久化事件无 `target_base_sha` 时，按 Issue 作用域
     复用上述快照，作为 `existing_base_sha/ref` 进入既有解析优先级链。
3. `src/domains/runtime/routes/webhook.py`
   - `a2a_base_sha_resolve_endpoint` 在目标事件自身无既有快照时，同样按 Issue 作用域复用最近已解析快照。
4. `src/domains/runtime/routes/events.py`
   - redispatch 路由复用既有 `require_runtime_read`（worker `tk_` 或 `user_scope`），`src/api/deps.py` 无新增鉴权函数，仅同步其 docstring 说明复用面；
   - `_run_redispatch` 入口增加 worker 归属校验：同仓、token 会话任务 `event_seq == seq` 或事件
     payload 的 `source_event_seq/source_seq/ref_seq` 指向本会话任务事件；禁止 worker 清除自循环标记。
5. 契约与文档
   - 重生 `src/api/frontend/shell/openapi.json`（events_redispatch `x-token-scope` → dual）；
   - 更新 `docs/openapi/08-events.md`、`help/api/08-events.md`。

## 测试
`tests/runtime/test_issue_7846_compensation_paths.py` 覆盖：
- resolve 回填 → 新 handoff 事件复用该 sha 且未落 no_associated_pr；
- worker 会话可重派自身派生事件；无关任务/跨仓/tko_/清除自循环标记被拒绝。
