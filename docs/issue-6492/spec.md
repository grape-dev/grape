# Spec: Issue #6492 — obs logs 行补齐 task_id/runtime_id 打标 + 查询侧未打标判定与 field_coverage

> 承接 Issue 既有 ready 级 Spec（见 Issue 评论），本文档为 coding 侧落点细化。

## 目标

`obs_log` 每行可归属到 task 与 runtime；带 `task_id` 查询命中 0 行时能区分「无匹配」与「未打标」；响应暴露 `field_coverage` 填充率。

## 根因（代码事实）

- 写入侧：worker WARNING/ERROR 经心跳 `log_lines`（`LogLineBody{ts,level,message}`）上报，服务端 `runtime.py:_heartbeat_impl` 落 obs_log 时 `runtime_id` 硬编码 0、`task_id` 不传 → 只能靠 `logs.ingest` 的正文正则 `[task t_xxx]` 抽取；worker 日志正文实际形如 `[Agent:qa|repo:...|engine:...]`，无 `[task ...]` 前缀 → task_id 落空串、runtime_id 落 0。
- 查询侧：`logs.query()` 带 task_id 命中 0 行即返回 `{total:0,items:[]}`，无未打标标识、无 coverage。

## 改动点

1. **写入侧逐行打标**（`src/domains/runtime/routes/runtime.py` 心跳落库段）：
   - `LogLineBody` 增加可选 `task_id` 字段（worker 侧上报时按执行上下文填）。
   - 服务端心跳落库时行内显式 `runtime_id` 优先；行内缺失时用心跳 `runtime_ids` 回退解析——恰为单值时落该值（凭据下唯一在线 runtime，行级归属无歧义），多值不猜（落 0，新 worker 行内打标上线后自愈）。
2. **worker 侧逐行注入**（`src/domains/runtime/engine/agent.py`）：
   - `_WorkerLogHandler.emit` 从 LogRecord 读 contextvar 绑定的 task_id（`log_context` 扩展 task_id 维度）与 task 行 runtime_id。
   - `_execute_task` 的 `log_context` 增加 task_id/runtime_id 绑定。
3. **查询侧**（`src/domains/insight/observability/logs.py query()`）：
   - 带 task_id 且 total=0 时，在同一可见范围（复用 where 去掉 task_id 条件）判是否存在 task_id 非空行 → 返回 `untagged_scope=true` 标识（等价语义：范围内无任何已打标行）。
   - 响应附 `field_coverage`：`{task_id: {filled, total, ratio}, runtime_id: {...}}`，口径与全量查询一致（同一 where + 时间窗）。
4. **路由透传**（`src/domains/insight/routes/observability.py`）：query() 返回值直出即可（FastAPI dict 序列化），无需单独改路由；CLI `grape obs logs` 契约驱动透传 JSON，默认输出语义不变。

## 测试 seam

`logs.query()` / `logs.ingest()` 公开接口（tests/insight/test_obs_logs.py 已有先例）+ 路由层 TestClient。三分支：有键命中 / 无键未打标 / coverage 计算。

## 不做

- 历史行回填。
- #5039 since/until 解析、#6485、#4938。
