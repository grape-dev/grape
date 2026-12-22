# Issue #7470 — 设备/引擎重连与健康度分级清零

## 目标

本地设备/引擎在宿主机重启或断网重连后自动重新上线；开流水线时不再把健康度 100 的
引擎误置为 0；已归零引擎具备可验证恢复路径。

## 现状与根因

- 重注册与心跳保活链路已存在（`engine/agent.py::_reregister` / `_presence_heartbeat_loop`，
  服务端 `routes/runtime.py::runtime_register` 按 `(credential_id, lower(name))` 幂等 upsert
  并刷新 `last_seen_at`/在线态）。
- 健康度清零是二值判定：`health_scorer._fetch_heartbeat` 只要 `probe_status` 在
  `PROBE_FAILURE_STATUSES` 就返回不可达 → 分数 0。单次探活抖动（含启动期并发占用）
  即等价于真离线，且写缓存后不再自愈。

## 范围

- In：`engine/health_scorer.py` 心跳分级、`engine/probe_dispatch.py` 并发占用分类、
  `routes/runtime.py` 心跳落库与健康重算入口、重注册/健康跃迁原因码日志。
- Out：派发决策与任务成败判定、凭据签发、云沙箱 `backend_status`（#7393）。

## 验收

- 心跳过期超阈值（默认 `max(100s, 15s×3)`）→ `heartbeat_expired`，健康分 0。
- 心跳新鲜 + 探活单次失败 → `probe_transient` degraded，保留原分。
- 启动期并发占用 → `concurrent_occupied` degraded，不进入 `probe_fail_count` 连败链。
- 0 分引擎强制重算后心跳恢复即回到原分（`POST /api/runtime/admin/machine-health/{id}/recalc`）。
- 重注册幂等（既有 upsert 键）不产生重复引擎行。

## 观测覆盖（A13 口径）

- **Metrics**：新增 `grape_runtime_health_transition_total{event,reason}`（健康跃迁）、
  `grape_runtime_machine_health_recalc_total{outcome}`（强制重算入口调用）、
  `grape_runtime_reregister_event_total{event,trigger,result}`（重注册触发/成功/失败）。
  三者在 `health_scorer` / `agent` 内按既有 registry 锚点模式注册，`/metrics` 出样本。
- **Logs**：`runtime_health_transition` / `runtime_reregister_event` / recalc 结构化日志保留，与 Counter 同源同原因码。
- **Traces**：`runtime.reregister.cycle`（重注册触发/结果，属性 trigger/engine_count/ok/runtime_ids）与
  `runtime.health.transition`（健康跃迁事件，属性 event/reason/prev_score/new_score）经
  `src.kernel.otel.feature_span` 建 span；`runtime.health.compute` 覆盖一次健康分重算。OTel 未启用时零开销空上下文。
- **Profile**：上述路径外层包 `src.kernel.profiling.feature_profile({"feature": "runtime.reregister|runtime.health"})`；
  runtime 进程入口（`engine/agent.py::main`、`api/grape_worker_server.py` lifespan）调用
  `configure_from_env`，未设 `GRAPE_PYROSCOPE_ENDPOINT` 时零开销 no-op。
