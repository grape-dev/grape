# Plan: Issue #5380

## 实现路径
1. `failure_info.py` 新增：
   - `is_workspace_stage_error(text)`：懒加载 `repogit.parse_baseline_error_text`，另识别 `error_code=WORKSPACE_BASELINE_UNAVAILABLE`；
   - `_stage_override` / `_term_cause_text`：阶段异常归因 + 原始终止线索（信号名 / cause 标签）；
   - `classify_root_cause(info)`：workspace / engine / dispatch 三分流。
2. 扩展 `build_failure_info` / `parse_failure_info` 支持 `upstream_error_type` / `cause` 增量字段。
3. 四个收口入口（`finalize_failure_info` / `fallback_failure_info` / `failure_info_for_exit` / `failure_info_for_cascade`）统一判据，保留显式 cause 优先；`failure_info_from_exception` 同步映射 WorkspaceBaselineError。
4. `runtime/public.dashboard_failed_tasks` 以相关子查询带出 `events.failure_info`；`dashboard.get_ops_overview` 解析后挂到 failed_tasks。
5. `events_view._task_events` 为 `task_failed` 增加 `root_cause`，`detail` 原样保留。

## 测试
- 新增 `tests/runtime/test_issue_5380_workspace_stage_attribution.py`：四入口回放、半截文本不误判、真实 SIGTERM、阶段异常+终止、显式 cause 优先、根因类别。
- `tests/insight/test_obs_events_view.py` 新增 task_failed root_cause 集成用例（事件 failure_info → 任务视图）。
- 回归：`test_issue_3433_failure_info.py` / `test_issue_4448_term_cause.py` / `test_issue_4902_finish_reason.py` / obs events 全通过。