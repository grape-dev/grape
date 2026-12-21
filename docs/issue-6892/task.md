# Task: Issue #6892

- [x] `event_store.close_inflight_events_for_handoff_on_cursor`：目标事件同事务内收口源场景 issue 节点，返回回滚快照；异常抛给调用方回滚整个事务。
- [x] `event_store.reopen_handed_off_events`：派发失败时按快照还原源节点与阶段守卫。
- [x] `event_store.find_inflight_issue_node`：同单在途 issue 节点查询（统一 `db`/`db_lock` 原语）。
- [x] `_cross_pipeline_handoff`：源场景取自发起事件/真实绑定场景；收口随目标事件落库原子完成（先收口后派发）。
- [x] `a2a_dispatch_guard.append_guarded_a2a_event`：issue 节点 Issue 粒度在途互斥 + `event_skipped`（`issue_node_inflight_mutex`）留痕。
- [x] `tests/runtime/test_issue_6892_handoff_inflight_close.py`：真实路由 + 真实 `run_a2a_dispatch` 覆盖收口/queued/失败还原/并发/互斥/终态重派。
- [x] 相关既有测试回归（#6227 通过；#1667 为基线既有失败）。