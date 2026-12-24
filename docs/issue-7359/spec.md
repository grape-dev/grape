# Issue #7359 Spec：obs logs 行缺 task_id/runtime_id

> 依据：Issue #7359 正文（2026-12-17 一小时窗口扫描结论）。

## 现状

`grape obs logs` 返回的行 `task_id` 恒为空串、`runtime_id` 恒为 0：

- worker 心跳落库路径（`POST /api/runtime/heartbeat` 的 `log_lines`）把 `runtime_id` 写死为 0，
  且只把原文交给 `logs.ingest`，不传任何任务/引擎主键；
- `logs.extract_context` 只认 `[task t_xxx]` 一种正文形态，而现网 worker 行是
  `... (seq=274016 task_id=t_222b07c9d3dc ...)` 与 `[Agent:qa|repo:o/r|engine:<实例名>]`，
  任务号因此进不了结构化列；
- 用户面 `query()` 没有 `runtime_id` 过滤参数，也无法把「无主键」与「空串主键」区分开；
- `--since/--until` 直接做字符串比较，带偏移量的时间（`+08:00`）与库内 UTC ISO 不可比。

结果：`grape obs logs --task_id <id>` 恒返 0 行，逐任务日志下钻整链不可用（复现 #6492）。

## 目标

1. 写入侧落结构化主键：worker 心跳通道的每行日志带 `runtime_id`（能解析引擎实例名/数字 id 时）
   与 `task_id`（正文含 `task_id=` / `task=` / `[task t_xxx]` 时）。
2. 查询侧按列生效：`task_id` 精确过滤保留，新增 `runtime_id` 过滤参数，同走 SQL 列。
3. 无主键的行在响应里显式 `task_id: null` / `runtime_id: null`，不以空串/0 混淆「未知」与「空」。
4. `since/until` 归一成 UTC ISO 后再比较，带偏移量时间可用（归一实现归 #6936 的 `time_window`，本单只验证不回退）。

## 范围

- 在范围：`src/domains/insight/observability/logs.py`（抽取、入库、查询）、
  `src/domains/insight/routes/observability.py`（`/api/obs/logs` 参数）、
  `src/domains/runtime/routes/runtime.py`（心跳 `log_lines` 落库）。
- 不在范围：`grape obs logs` CLI 侧的 `--runtime_id` 开关（`grape-cli` 独立仓库）、
  历史数据的回填（已入库行主键不可恢复）、`#7002` 与 `facets` 一致性的独立排期项。

## 验收

1. 心跳上报一条 `[Agent:coding|repo:o/r|engine:<实例名>] ... task_id=t_x` 日志后，
   `obs_log` 行 `task_id=t_x`，`runtime_id` 为该实例名解析出的引擎 id（解析不到时取本次心跳的
   唯一 runtime id；多引擎且解析不到时留空=null）。
2. `/api/obs/logs?task_id=t_x` 返回该行；`?runtime_id=<id>` 只返回该引擎的行。
3. 无主键的行在响应 items 里 `task_id is None`、`runtime_id is None`。
4. `?since=<+08:00 时间>` 与等价 UTC 时间命中相同行集合。