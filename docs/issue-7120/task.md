# Task: Issue #7120

- [x] `event_store.find_inflight_issue_node`：新增 `agent_type` 参数（默认 `issue`）。
- [x] `a2a_dispatch_guard.append_guarded_a2a_event`：编码在途互斥 + task id/分支提示 + `event_skipped`（`coding_node_inflight_mutex`）留痕。
- [x] `webhook.a2a_endpoint`：编码硬互斥命中时 `queue=true` 不入队。
- [x] `webhook._a2a_guard_skip_response`：编码互斥响应/审计携带在途 task id 与分支。
- [x] `branch_guard.check_target_base_snapshot`：以快照校验交付分支基线。
- [x] `branch_guard.preflight_push` / `_hook_main`：接入快照校验（同一口径）。
- [x] `tests/runtime/test_issue_7120_coding_inflight_mutex.py`
- [x] `tests/runtime/test_issue_7120_push_base_snapshot.py`
- [x] 相关既有测试回归（#6892/#5514/#2314/#993/#6075/#5986/#6189/#2890 等通过；#1770/#1973/#1667 等 30 项为基线环境既有失败，改动前后失败集合一致）。