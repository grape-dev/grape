# Issue #7359 任务拆解

1. `logs.extract_context` 补 `task_id=` / `task=` 形态；新增 `extract_runtime_id`。
2. `logs.ingest` 在未显式给 `runtime_id` 时从正文补。
3. `logs.query` 加 `runtime_id` 过滤、响应主键 null 归一、since/until 时间归一。
4. `/api/obs/logs` 加 `runtime_id` 参数并透传。
5. `runtime.py` 心跳 `log_lines` 落库段逐行解析 `runtime_id`（引擎实例名 → id 走
   `resolve_instance_id`，按批次缓存），解析不到时取本次心跳唯一 runtime id。
6. 测试（走端到端路径）：
   - 心跳带 `log_lines`（含引擎标签 + `task_id=`）→ `obs_log` 行主键落列；
   - `/api/obs/logs?task_id=` 与 `?runtime_id=` 命中该行；
   - 无主键行响应 `task_id is None` / `runtime_id is None`；
   - `since` 带 `+08:00` 与等价 UTC 命中同一行集合。