# 方案设计：Issue #7747 派发路由缺参校验与结构化错误

## 改动点一：`src/domains/runtime/engine/service.py`
- 新增 `EnqueueParamError(ValueError)`（携带 `error_code` / `retryable`）与子类 `DispatchRouteError`（`DISPATCH_ROUTE_MISSING`），既保留 `except ValueError` 兼容，又让事件管道能识别结构化 dispatching 错误。
- 新增 `ensure_dispatch_route(ctx: DispatchRouteContext)`：
  - 有效正整数 `runtime_id` 或非空 `pool_agent_type` → 原样放行；
  - 两者缺失 → 仅在 `agent_type` 非空时回退场景绑定引擎池（`pool_agent_type=agent_type` + 场景 `pool_engine_ids`，池 id 过滤为正整数后回写）；`agent_type` 为空或场景池不可用 → 抛 `DispatchRouteError`；
  - 显式 `runtime_id` 非正整数（负数/非整数）→ 抛结构化 `EnqueueParamError`。
- `enqueue_task` 入口调用 `ensure_dispatch_route`，`agent_session_id` 缺失与空池守卫改为结构化 `EnqueueParamError`。

## 改动点二：`src/domains/runtime/pipeline/event_pipeline.py`
- `_enqueue_pipeline_task` 路由判定后调用 `ensure_dispatch_route`；缺失且回退失败时以 `DISPATCH_ROUTE_MISSING` 结构化错误收口，不再记为 `CREATE_TASK_FAILED`。
- `enqueue_task` 抛出的 `EnqueueParamError` 在异常处理中按自身 `error_code` 记录失败原因与诊断字段，不进入 `CREATE_TASK_FAILED` 计数分支。

## 改动点三：`src/domains/runtime/routes/events.py`
- `_enqueue_task_verified` 的失败收口仅在非结构化错误时记 `CREATE_TASK_FAILED` 指标；异常携带 `error_code` 时保留结构化错误码并跳过该指标。

## 测试
- `tests/runtime/test_issue_7747_enqueue_route_params.py`：覆盖场景池回退成功、场景池不可用结构化错误、事件管道结构化错误落库、显式 runtime_id 直投与池路由兼容、池 id 过滤回写、非法 runtime_id 拒绝、无 agent_type 缺路由、重派结构化错误跳过创建失败指标。