# Issue #5453 · 任务拆解与完成情况

- [x] 核实 `sweep_stall_observability` 调度接线（scheduler.py:4414 已接线）。
- [x] `notify._KIND_META` 补 `stalled/runtime_stalled/runtime_blocked`，标题 + WARNING 色。
- [x] `notify.build_card` 增阶段/时长/原因/问题原文字段 + 「重派本阶段」入口；handoff_alert 补 Issue 链接。
- [x] `notify` payload 键集补字段；`notify_user/enqueue/schedule/notify_issue_event/notify_repo_group` 透传。
- [x] `notify_user` 扇出前 MRU 排序 + paused 降级 note（安装级判定，兼容同类型健康安装）。
- [x] `outbox.recent_sent_channels` + `channel_health.recent_successful_channels` 只读 MRU 口。
- [x] `stall_observe.result_looks_like_question`（形态②启发式）经 runtime public 透出。
- [x] `stall_observe.build_retry_url` + `dispatch_observability_notification` 携带卡片四要素。
- [x] `patrol.detect_no_handoff_tasks` 归因 `question_unanswered` + 问题原文。
- [x] `patrol.notify_patrol_findings`：本轮新 findings 送达归属人（episode 幂等）。
- [x] 新增单测：`tests/runtime/im/test_issue_5453_stall_notify.py`、
  `tests/runtime/test_issue_5453_stall_observe.py`、
  `tests/mgmt/test_issue_5453_patrol_stalled_notify.py`、
  `tests/mgmt/test_patrol_no_handoff.py`（形态②两例）。
- [x] `make lint` + `scripts/check-arch.py` 通过。