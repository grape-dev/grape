# Issue #7359 方案设计

## 根因与落点

| 缺口 | 位置 | 做法 |
|---|---|---|
| 心跳通道把 `runtime_id` 写死 0 | `runtime.py` `_heartbeat_impl` 的 `log_lines` 落库段 | 逐行解析引擎实例名 / 数字 id 得 `runtime_id`；解析不到时，本次心跳只带一个 runtime id 就用它，否则留空 |
| 正文形态漏抽 `task_id` | `logs.extract_context` | 在 `[task t_x]` 之外补 `task_id=` / `task=` 两种现网形态 |
| 数字引擎 id 散在正文里 | `logs` 新增 `extract_runtime_id` | 识别 `runtime_id=` / `engine_id=` / 裸 `runtime=` 的数字值，入库前补齐；带小数或时间单位的数字（`runtime=3.12`、`runtime: 1.5s`）不是主键，不抽 |
| 查询无 `runtime_id` 过滤 | `logs.query` + `/api/obs/logs` | 加 `runtime_id` 参数，`runtime_id>0` 时才进 WHERE |
| 空串 vs 未知混同 | `logs.query` items 组装 | `task_id` 空串 → `None`；`runtime_id` 0 → `None` |
| 偏移量时间不可比 | `logs.query` since/until | 已由 #6936 的 `time_window.resolve_window` 在 WHERE 前归一；本单只补回归用例，不另起第二套归一 |

## 关键设计

1. **写入侧仍单点**：三条通道（worker 心跳 / `/api/obs/logs/ingest` / 主控 logging bridge）都汇到
   `logs.ingest`，主键补全只做在 `ingest` 与心跳调用点，不新增链路。
2. **引擎名 → id 只在 runtime 域解析**：`resolve_instance_id`（双名匹配）已有唯一实现；心跳落库段
   按批次缓存 `name → id`，同一次心跳里同名日志只查一次，不给 15~20s 一次的心跳加热路径。
3. **不猜**：解析不到主键就留空（null），不用「最近任务」之类推断填充，避免把日志挂到错误任务。
   同理，时间窗口归一只有 `time_window.resolve_window` 一处实现，不在 `query()` 里复制一份。
4. **存储不变**：列口径（`task_id TEXT DEFAULT ''`、`runtime_id INTEGER DEFAULT 0`）与历史行保持兼容，
   null 只在响应侧表达；历史行无法回填，`--task_id` 只能命中新写入的行。

## 风险

- 心跳通道新增一次 `name → id` 解析（仅在有 `log_lines` 且正文含引擎标签时触发，且按批次缓存）。
- `runtime_id` 响应由 `0` 变 `null`：前端 `ObsView` 已有 `it.runtime_id || '—'` 兜底，CLI 侧输出空值。