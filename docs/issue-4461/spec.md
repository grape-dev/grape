# Issue #4461 需求文档：云沙箱执行链消费 usage 事件并补齐模型归因

## 1. 背景与现状（证据来自 Issue #4461 与 VOD 分析）

某云沙箱 provider（现网实例此处脱敏）近 1 小时 5 次执行（事件 seq 属生产序号，此处脱敏）：
`engine_model` 为空、`engine_model_source=unknown`、`engine_models=[]`；对应 task_id 在
`obs_llm_usage` / archive 中 0 行。同窗口非云沙箱任务（<task_id redacted>）usage 行正常。

三条断链（`weekly-13-sandbox` 基线核对）：

1. `src/domains/runtime/engine/cloud_worker.py` 的执行事件循环只分支
   done / error / text / reasoning / step_start / step_finish / tool_use / tool_result，
   **没有 usage 分支**，也没有 `UsageCollector` 的 `start()/feed()/finish()` —— 上游产出的
   usage 事件被静默丢弃；
2. 上游确实产出：`hermes_acp._run_acp_session()`（#727）在 PromptResponse 后
   `yield ("usage", rec)`；`executor` 的 atomcode 分支 `yield ("usage", parsed["usage"])`；
   `usage_collect.feed()` 本来就专门处理 `evt_type == "usage"`；
3. 本地对照路径完整：`direct_executor` 有 `master_usage_for_task()` → `_mu.feed()` →
   `_mu.finish()` 三步；云路径三步都没有。模板注册也不写顶层 `model`，导致事件详情
   「用量优先」「配置回落」归因两路同时失效。

## 2. 目标

云沙箱执行链（cloud_worker → sandbox）任务结束后，与 worker/direct 同口径把 LLM token
用量写入 `obs_llm_usage`，并让事件详情 `engine_model` 可归因。

## 3. 范围

In scope：
- `cloud_worker._cloud_execute_task` 消费 usage 事件并实时上报，终态 drain 兜底；
- `UsageCollector.finish()` 补 `_fed` 回退（账本在沙箱内、主机不可见时）；
- 账本型引擎（aishell-dsh / hwcloud）杀箱前导出账本再解析；
- 模板注册补顶层 `model`（真实来源才写）；
- 新增回归用例（mock 事件，不依赖真实引擎/真实沙箱）。

Out of scope：
- 不改 `obs_llm_usage` 表结构、不改 `/tasks/{id}/usage` 契约与归属反查规则；
- 不修 `#4151` 的 `_cleanup`/`_tmpdir` 本体；本单只 `finish` 一次，不启用二次 finish 重试；
- 不做历史台账回填，不动 `agent_tasks.usage_json` 会话续接指针。

## 4. 验收标准

- [ ] 云任务完成/取消/超时三条路径结束，`obs_llm_usage` 均可查 task_id 行（取消/超时允许仅已发生轮次）
- [ ] in/out token 非零；同一 `(task_id, source, model, turn)` 重放只更新不新增行（幂等）
- [ ] 事件详情 `engine_model` 非空，`engine_model_source` ∈ {usage, config}，不再 unknown
- [ ] aishell 的 `context usage` 字符串不产生台账行
- [ ] worker/direct 路径用量采集无回归；新增用例覆盖云路径 mock 上报与 `_fed` 回退
- [ ] 全部现有测试通过（本仓基线已有的 7 个陈旧用例失败见 PR 说明，非本单引入）