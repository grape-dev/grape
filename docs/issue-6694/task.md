# Tasks: Issue #6694

1. [x] 代码线索考察：`_execute_task` 失败分流 / `_handle_environmental_failure` / `_write_failure_state` / `_scan_task_once` 续跑闸门。
2. [x] 红：新增 `tests/runtime/test_issue_6694_normal_failure_accounting.py`（3 tick 计数/退避/熔断告警 + 成功/跳过清空），先在未修复基线上确认变红。
3. [x] 绿：`scheduler.py` 五处改动（常量 / `_offline_duration_pair` / `_alert_task_failure` / `_handle_normal_failure` / `_execute_task` 分流）。
4. [x] 回归：跑 6694 新测试 + `test_issue_3800_autopilot_offline_backoff.py` + 调度相关存量测试。
5. [x] 自审查（5 轴 + pre-pr 增量检查）→ 建 PR（base=dev-liufei）→ Issue 评论 → A2A QA。
