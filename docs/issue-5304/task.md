# Issue #5304 Task Breakdown

- [x] 新增 `qa_dispatch_recovery.py`（failed/重试/告警）
- [x] `service._auto_advance_after_complete` / `run_auto_advance_hook` 接线
- [x] `issues_center.writeback_issue_on_pr_merged` + `event_pipeline` 接线
- [x] `event_store.append_terminal_suppressed_event` 支持 reason 覆盖
- [x] `event_pipeline` 终态单用户评论落待补投事件
- [x] 新增 `terminal_replay.py` 并在 resume 路由接线
- [x] 新增回归测试 `test_issue_5304_silent_failure_recovery.py`
- [x] 回归测试 + lint + 架构检查
