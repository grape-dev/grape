# Plan: Issue #4902

## 单一来源

新增 `src/domains/runtime/engine/finish_reason.py`：纯函数推导 `finish_reason/terminal/
stalled`、成功口径 `counts_as_success`、聚合 `completion_mismatch`。写入侧与读取侧共用。

## 写入侧

- `service.update_task_status`：终态写入前按本次 status/exit_code/errors/result 推导三元组，
  透传给 `_cascade_event_terminal` → 失败事件的 `failure_info` 落 `finish_reason/terminal/stalled`；
- `scheduler._finalize_no_progress`：传 `failure_phase=stalled`，无进展任务不再以活跃态滞留；
- `scheduler._sweep_pending_self_report_timeouts`：超时事件归因显式写 `finish_reason=timeout`；
- `failure_info.parse_failure_info`：读取时保留终态三元组，避免被裁剪。

## 读取侧

- `routes/issues._group_events_by_issue`：补取 exit_code/failure_info，事件行附终态三元组；
- `_pipeline_from_events` / `_pipeline_from_archive`：段及 `output` 透出三元组；
- `api/pipeline_status`：段查询透传 exit_code/errors，task_ref/result_ref 据此推导三元组；
  `enrich_pipeline_business_status` 叠加 completion mismatch（stage_not_advanced / no_delivery，
  人工闸门 pending_review 抑制）；
- `health_scorer`：窗口纳入 timeout_failed，completed 非零退出计失败；超时/静默挂起
  引擎不再被判健康。

## 测试

`tests/runtime/test_issue_4902_finish_reason.py`：三类复现场景 + liveness/health_scorer/
pipeline 聚合回归；并回归既有 no_progress / pipeline / health 用例。
