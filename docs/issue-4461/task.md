# Issue #4461 任务拆解

| # | 任务 | 文件 | 状态 | 验收点 |
|---|---|---|---|---|
| T1 | `UsageCollector.feed()` 返回记录 + 单调 turn；`_fed_records()` 按 turn 去重、全 0 不入账 | `src/domains/runtime/engine/usage_collect.py` | 完成 | 单元用例 `TestFeedTurn` |
| T2 | `finish()` 口径：直报优先（#727）/ 账本兜底（#4461） | 同上 | 完成 | `TestFinishPrecedence` |
| T3 | 云沙箱账本支持：`sandbox_home` / `ledger_export_specs()` / `accept_exported()` / aishell `session_file` | 同上 | 完成 | `TestSandboxLedgerExport` |
| T4 | `_CloudUsageReporter`：实时逐轮上报 + 终态 drain + 账本导出 + 显式告警 | `src/domains/runtime/engine/cloud_worker.py` | 完成 | `tests/runtime/test_cloud_usage_report.py` |
| T5 | 执行循环接线（只消费含 token 的 dict；done 捕获 oc_session_id） | 同上 | 完成 | `TestRealtimeReport` / `TestSemanticIsolation` |
| T6 | 终态 drain 排在 `_sandbox.kill()` 之前（shield + 60s 超时） | 同上 | 完成 | 代码顺序审查 + 取消/超时路径 |
| T7 | 模板注册顶层 `model`（真实来源才写）+ `_changed` 纳入 model 变化 | 同上 | 完成 | `TestTemplateModelRegistration` |
| T8 | `read_file_bytes` 二进制形态（zstd 账本不被 UTF-8 污染） | `src/domains/runtime/agents/sandbox/backends/cubesandbox.py` | 完成 | `tests/runtime/test_cubesandbox.py` |
| T9 | 文档：spec / plan / task | `docs/issue-4461/` | 完成 | 本目录 |
| T10 | 回归：insight / usage_dispatch / cloud_worker / cubesandbox / repogit / #3482 / #2245 | tests | 完成 | 见 PR 测试结论 |

## 验收矩阵

| 验收标准 | 覆盖用例 |
|---|---|
| 完成/取消/超时均有 task_id 行（已发生轮次） | 实时上报 + `finally` drain（`TestDrain`） |
| 同 `(task_id, source, model, turn)` 重放只更新不新增 | `TestReplayIdempotency`、`TestDrain::test_drain_resends_failed_and_skips_already_sent` |
| `engine_model` 非空且 source ∈ {usage, config} | `TestRealtimeReport::test_usage_dict_reported_immediately`（usage）、`TestTemplateModelRegistration`（config） |
| aishell `context usage` 不落台账 | `TestSemanticIsolation`、`TestContextUsageIsolation` |
| worker/direct 无回归 | `tests/insight/test_obs_llm_usage.py`、`tests/runtime/test_usage_dispatch.py` |
| 云路径 mock 上报 + `_fed` 回退用例 | 两个新增测试文件 |