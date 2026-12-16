# Issue #6810 方案

## 现状
`resolve_task_server_env` 在候选链全部失败时注入空 `GRAPE_SERVER_URL` + degraded 标记
（#6700），executor 侧 `ensure_task_business_base_env` 在引擎执行前 fail-closed。失败
发生在派发之后，任务先落库再空转，正是 #4507 回归形态。漏注入（未解析 env）则落成
`server_url_missing`。

## 改动
1. `business_api_probe_metrics`：新增 `grape_business_api_task_env_inject_fail_total{reason}`，
   `observe_task_env_inject_fail(reason)`，reason 取固定枚举控基数。
2. `prompt_builder._resolve_business_base` 在返回空基址的分支把真实失败分支
   （no_candidate / candidates_rejected）写入可选 `fail_out`；`resolve_task_server_env`
   据此每次注入只记一次指标，不再重算候选链。
3. `event_pipeline.block_task_env_inject_failure`：判据 = `GRAPE_SERVER_URL` 为空且
   无 degraded 标记（漏注入 → `server_url_missing`）。命中即 `_fail_event` + 创建失败
   告警；degraded 分支放行交 #6672。指标已由解析侧记账，闸门不重复计数。
4. `engine.service.enqueue_task` 是注入链唯一收口——所有入队入口（主派发/重派/
   chat/IM/scheduler）都经这里：落库前调用方未带 `GRAPE_SERVER_URL` 则补解析注入
   （已有注入不重探测），再调用该 gate；gate 命中抛 `TaskEnvInjectBlocked`，不建 task。
   主派发链捕获后直接返回空，不落 dispatched 回执。
5. 读取侧 `ensure_task_business_base_env` 保留 fail-closed，并把 missing / degraded 计入同一指标。

## 边界
degraded 的探测根因（nginx 403）仍归 #6672，本单不阻断、只放行给执行侧 fail-closed。
本单只把「漏注入空基址不落库」前移到派发前，并统一到单一入队收口。