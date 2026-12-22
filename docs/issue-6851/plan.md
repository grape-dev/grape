# Issue #6851 方案设计

## 背景分析
`DEVOPS_EVENT_TYPE` 由 `executor.stream_agent`（通用 CLI）与 `_stream_acp`（hermes/codearts/atomcode/aishell 等 ACP 引擎）写入，两条路径都取同一个 `event_type` 参数。此前注入分散、依赖调用方逐处透传：

- 通用路径先写 `env["DEVOPS_EVENT_TYPE"] = event_type`，`_apply_runtime_env_contract` 只在 `event_type` 非空时覆盖——worker 传参为空时，`env_extra` 里即便有真值也不会生效，最终落空串。
- 会话 env（`chat_session_env_extra`）未携带 `DEVOPS_EVENT_TYPE`，会话任务真值仅靠 task 行 `event_type` / 调用方透传两条旁路。
- 缺值只有通用契约告警（与其它变量合并成一行），无可按 marker 聚合的专用告警；任务启动日志无 env 键清单可对账。

## 方案

### 1. 统一事件类型解析（`event_pipeline.resolve_dispatch_event_type`）
`evt.type`/`evt.event_type` → `events` 行按 `seq` 回查 → chat 内在来源回填 `chat`。解析不到返回空串（不臆造其它类型）。派发入口 `_enqueue_pipeline_task` 与 `create_direct_task` 共用，任务行与 env 快照同源写入。

### 2. executor 侧取值口径收敛（`executor._resolve_event_type`）
入参 → env 快照 → `event_seq` 回查；结果回写 env。worker 传参为空时不再抹掉快照真值，direct 与 worker 读到同一真值。`_apply_runtime_env_contract` 以解析后的值做域分级与补齐。

### 3. 会话 env 补注入（`chat_session_env_extra`）
会话真实来源是会话消息，env 快照恒注入 `DEVOPS_EVENT_TYPE=chat`。VOD 会话派发（`vod_handler_async`）同样把真实事件来源写入 `_contract_env` 与入队 `event_type`，空 `type` 键回退 `vod_signal`。

### 4. 缺值结构化告警与启动日志
- `_apply_runtime_env_contract` 在 `DEVOPS_EVENT_TYPE` 为空时输出稳定 marker `DEVOPS_EVENT_TYPE_MISSING`（含 seq / task_id / issue_id / repo / backend / agent_type），并记结构化指标。
- `_log_task_env_keys` 在装配收尾按 `task_env_file.is_sensitive_name` 标注敏感键，只打印键名（plain / sensitive 两组），不打印值；通用 CLI 与 ACP 两条路径都调用。

## 测试计划
- `tests/runtime/test_issue_6851_event_type_dispatch.py`：解析口径（evt/seq/chat/未知）、`_apply_runtime_env_contract` 的 env-快照优先与 seq 回查、缺值 marker、env 键日志不泄漏敏感值、chat env 注入。
- 复用既有 #2395/#3905/#4819/#5030/#6190/#6299 回归套件保证零回归。

## 风险与兼容
- 解析只读，不改变非空入参行为；env 快照已是派发事实源（#4819），以其为回退是既有口径。
- 接管占位任务使用占位事件类型而非真实来源，不写入 env 快照，避免哨兵值污染。
- 技能侧「issues detail 反推」兜底保留。