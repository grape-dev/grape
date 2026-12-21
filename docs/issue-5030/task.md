# Issue #5030 Task — 任务拆解

- [x] T1 `event_store.event_type_for_seq(seq)`：写/读侧共用的按 seq 回查 `events.event_type` 入口
      （异常/未命中返回空串，只记日志）。
- [x] T2 `event_pipeline._create_direct_task`：落库真实 `event_type`（双键 + seq 兜底）。
- [x] T3 `event_pipeline._create_failed_task` / `_enqueue_pipeline_task`：取键与兜底同口径。
- [x] T4 `service.enqueue_task`：空值时按 `event_seq` 兜底，失败不阻断入队。
- [x] T5 `agent._backfill_task_event_type` + `_execute_task_impl` 入口调用：读侧回填并落日志。
- [x] T6 `executor._apply_runtime_env_contract`：契约分级（两个条件变量降 debug）+ 文案上下文；
      `event_seq` 经 `stream_runtime → stream_agent → _stream_*` 透传。
- [x] T7 单测：`tests/runtime/test_issue_5030_event_type_backfill.py`（19 例）。
- [x] T8 回归：`tests/runtime/test_issue_3905_env_contract_completion.py` 断言随分级口径更新。
- [x] T10（QA F1）`record_runtime_env_contract_not_applicable` 独立计数 + `_skipped` 分支调用 + 单测。
- [x] T11（QA F2）`service.claim` / `claim_by_tag` 响应回填 `events.event_type`（远端拓扑）+ 单测。
- [ ] T9 上线后 24h 观测：`runtime env contract missing: DEVOPS_EVENT_TYPE` 归零、总量个位数（运维验收）。