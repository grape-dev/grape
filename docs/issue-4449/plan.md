# Plan: Issue #4449 — 建箱容量失败 reason 分流与退避重试

## 关键设计决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 重试调度位置 | worker 本地 sleep / worker `client.requeue` / server 终态钩子 | server 终态钩子（`fail_task` → `sandbox_setup_retry.handle_task_failure`） | `service.requeue_task` 有 #1071 活跃度守卫（`task_recently_active`，600s 窗口）：建箱失败前 worker 刚写过 task_messages，客户端 requeue 会被守卫拒收（recycled=False，任务悬在 running）。server 钩子是仓库既有模式（#403 `retry_transient_task`、#3928 failover 同位置），可原子回队且不占 worker。 |
| 退避节奏 | 3/8/15（engine-probe）/ 5/15/45 | 5/15/45，≤3 次（env `SANDBOX_SETUP_RETRY_BACKOFFS` 可配） | 需求收敛结论；engine-probe 批内退避保持 3/8/15 不动，避免退避叠加。 |
| 分类归属 | 扩展 `TRANSIENT_PATTERNS` / 独立分类函数 | 独立模块 `sandbox_setup_retry.classify_setup_error` | `TRANSIENT_PATTERNS` 只服务执行阶段流式失败；建箱阶段语义不同（模板/凭据错误默认不可重试），混用会让两阶段互相污染。 |
| 重试计数载体 | `agent_tasks.attempts` / `agent_tasks.errors` 结构化条目 | errors 单条累计 `SANDBOX_SETUP_STATS`（failed_count/retry_count/exhausted_count） | 不动 `attempts`（#403 的重试预算），且单条累计不会被 errors 5 槽截断丢历史尝试。 |
| 指标落地 | 新指标表 / task_messages 扫描 / errors 条目聚合 | errors 条目聚合（`alerts_sandbox_setup_metrics`） | 无 schema 变更；与 `task_timeout` / `model_config_alert` 同口径（agent_tasks 按窗口 + 签名），不引入消息表全表扫描。 |
| 容量预检回队 | 建箱后再失败 / 预检超限回队 | 预检超限 → `requeue(force=True)` + 跳过终态上报 | 原实现 requeue 被活跃度守卫拒收，任务实际仍 failed；新增 `force` 跳过守卫（预检即未开始建箱，守卫前提不成立），并按 `created_at=now` 推到队尾避免热循环。 |

## 实现路径
1. **分类层**：`src/domains/runtime/engine/sandbox_setup_retry.py`
   - `classify_setup_error(exc)` → `{reason, retryable, matched}`；白名单式匹配（`130597`/`no more resource` → `no_more_resource`；
     `quota exceeded|insufficient quota` → `quota_exceeded`；模板/凭据/401/403 → `user_config`；其余 `other` 不可重试）。
   - `format_setup_error()` 在既有 `sandbox setup failed: ...` 文案后追加 `[reason=...]`、耗尽时追加 `[retry_exhausted]`。
2. **建箱路径**：`cloud_worker._cloud_execute_task`
   - 建箱异常 → 分类 → 写 `sandbox_setup_failed{reason,provider}` 指标日志 → 返回带 reason 的 `_error`。
   - 容量预检超限 → `client.requeue(force=True)` + `_skip_terminal`，返回 `throttled` 而非 failed。
3. **上报路径**：`agent._wrap_inner` 识别 `_skip_terminal`（已回队）跳过 `_do_report(failed)`。
4. **终态钩子**：`service.fail_task` 在 #403 之前调用 `handle_task_failure`：记录指标条目 → 预算内调度 Timer 退避回队（`status='queued'`）；
   耗尽写 `SANDBOX_SETUP_RETRY_EXHAUSTED` + `[SANDBOX_SETUP_ALERT]` 告警日志，继续 fail 路径并写 `retry_exhausted` 结论。
5. **指标/告警**：`runtime.public.alerts_sandbox_setup_metrics()` 聚合 errors 条目；`insight.observability.alerts` 产出
   `sandbox_setup_failed` / `sandbox_setup_retry_total` 指标 + 两条种子规则（阈值走 `set_rule_threshold` 可配）。
   `（HTTP 查询端点延后；reason×provider 排障由 Prometheus 指标与告警详情承担）` 暴露按 reason/provider 维度的最近窗口计数（仓库可见性强制）。

## 影响面
- `src/domains/runtime/engine/sandbox_setup_retry.py`（新增）
- `src/domains/runtime/engine/cloud_worker.py`（建箱异常分流 + 预检回队）
- `src/domains/runtime/engine/agent.py`（`_skip_terminal` 消费）
- `src/domains/runtime/engine/service.py`（fail_task 钩子 + `requeue_task(force)`）
- `src/domains/runtime/engine/client.py`（`requeue` 回执 + force）
- `src/domains/runtime/routes/runtime.py`（requeue body 增加可选 force）
- `src/domains/runtime/public/__init__.py`（指标聚合原语）
- `src/domains/insight/observability/alerts.py`（指标 + 种子规则）
- `src/domains/insight/routes/observability.py`（reason 维度查询）
- `tests/runtime/test_issue_4449_sandbox_setup_retry.py`（新增）

## 风险与缓解
| 风险 | 缓解 |
|------|------|
| 预检回队热循环 | 回队改 `created_at=now` 推到队尾；只能由 provider 级 active/max 触发，成本为一次 provider 查询 |
| 进程重启丢 Timer | 与 #403 同款已知窗口（≤45s）；超窗由既有僵尸回收（30min）兜底，不影响终态正确性 |
| 分类误判把 user_config 判可重试 | 白名单匹配 + user_config 优先判定；默认 `other` 不可重试 |
| 与 engine-probe 退避叠加 | 本单只改建箱阶段；回归用例锁定 `_res_backoffs=[3, 8, 15]` 源码行为不变 |
| 与 #4447 收尾 422 交叉 | 重试调度只改 agent_tasks/events 状态，不依赖收尾 sandbox-status 上报成功 |