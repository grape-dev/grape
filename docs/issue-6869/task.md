# Issue #6869 · 任务拆解

| # | 切片 | 落点 | 验收 |
|---|---|---|---|
| 1 | 锁类错误判定与独立预算 | `cascade.py`（`is_db_lock_error`、`lock_retry_*`） | `is_db_lock_error` 只认 1205/1213 |
| 2 | 重试判据单点 + 三条入口接入 | `service._cascade_retry_decision`；`update_task_status` / `converge_event_to_task` / sweeper 降级重试 | 计次=1 时锁类仍能重试收敛；预算用尽后任务终态提交 + `failure_phase` |
| 3 | 归因透传 | `_cascade_event_terminal_impl` 单次读既有 phase | 事件 result 带 `未收敛原因=cascade_converge`，`error_code` 保留、`original_report_missing=false` |
| 4 | 自检分桶 | `audit_sourceless_cascade_compensations`、`build_deploy_state` | 四桶互斥；期望版本取 `GRAPE_EXPECTED_CODE_VERSION` / `meta.min_code_version`；构建更旧才 `deploy_lag`，无法定序 `build_unknown` 且无「未部署」 |
| 5 | 归因落库加固 | `_persist_cascade_failure_phase` + `_persist_cascade_failure_phase_deferred` | 锁内单次尝试；锁外独立短事务按预算重试，最终失败 `stage=cascade_failure_phase` 指标 |

测试：`tests/runtime/test_issue_6869_cascade_lock_attribution.py`（14 条，覆盖上表 1-5、
锁外 sleep、锁内单次尝试与锁外补写、期望版本端到端分桶）。

文档：`docs/issue-6869/{spec,plan,task}.md`。