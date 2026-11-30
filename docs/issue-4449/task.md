# Task: Issue #4449 — 云沙箱建箱容量类失败退避重试与容量预检

> 拆分与勾选状态（完成后打勾）。每个任务一个原子提交。

## 1. 分类层（新增模块）
- [x] `src/domains/runtime/engine/sandbox_setup_retry.py`：`classify_setup_error`（130597/no more resource →
      `no_more_resource`；quota → `quota_exceeded`；模板/凭据/401/403 → `user_config`；其余 `other` 不可重试）
- [x] 文案 `[reason=...]` / `[retry_exhausted]` 格式化与解析（`format_setup_error` / `parse_setup_reason`）
- [x] 退避梯度 5s/15s/45s（`SANDBOX_SETUP_RETRY_BACKOFFS` 可调）、累计计数 `SANDBOX_SETUP_STATS`

## 2. 建箱路径（worker）
- [x] `cloud_worker._cloud_execute_task` 建箱异常 → reason 分流 + `sandbox_setup_failed{reason,provider}` 指标日志
- [x] 建箱异常返回带 `[reason=]` 的 `_error`，耗尽时带 `[retry_exhausted]`
- [x] 容量预检超限 → `requeue(force=True)` 回队 + `_skip_terminal`（不再 failed），provider 指标
- [x] `client.requeue(force)` 回执 + route `RequeueBody.force` + `requeue_task(force)` 跳过 #1071 守卫

## 3. 上报路径（worker → server）
- [x] `agent._wrap_inner` 识别 `_skip_terminal`（已回队）跳过 `_do_report(failed)`
- [x] `service.fail_task` 接入 `sandbox_setup_retry.handle_task_failure`（#403 之前）
- [x] 耗尽 → `SANDBOX_SETUP_RETRY_EXHAUSTED` 记录 + `[SANDBOX_SETUP_ALERT]` 告警 + `retry_exhausted` 结论

## 4. 指标与告警
- [x] `runtime.public.alerts_sandbox_setup_metrics`（reason × provider 聚合）
- [x] `insight.observability.alerts`：`sandbox_setup_failed` / `sandbox_setup_retry_total` /
      `sandbox_setup_retry_exhausted` 指标 + 两条种子规则（5min ≥2，阈值可配）
- [x] `（HTTP 查询端点延后；reason×provider 排障由 Prometheus 指标与告警详情承担）`（可见仓库范围内按 reason/provider 查询）

## 5. 测试与门禁
- [x] `tests/runtime/test_issue_4449_sandbox_setup_retry.py`（30 用例：分类/梯度/fail_task 接入/耗尽/回队/force/指标/engine-probe 守卫）
- [x] `python3 -m pytest tests/runtime/test_repogit.py tests/runtime/test_issue_3482_workspace_order.py tests/runtime/test_issue_2245_git_writable.py -q`（66 passed）
- [x] `make lint`（EXIT=0）、`python3 scripts/check-arch.py`（RESULT: PASS）
- [x] 回归：`tests/runtime/test_transient_retry.py` / `test_cloud_worker.py` / `test_event_status_pending.py` /
      `test_issue_537_pending_self_report.py` 全绿（`test_1071_worker_restart_liveness.py::test_sweep_kills_task_without_activity`
      为每周基线既有失败，与本单无关，已用 stash 对照确认）

## 6. 交付
- [x] docs/issue-4449/{spec,plan,task}.md
- [ ] commit + push `feat/issue-4449`
- [ ] 创建 PR（base `weekly-13`）+ Issue 评论
- [ ] A2A 通知 QA 审查