# Issue #7470 — 任务拆解

- [x] 心跳三态分级与原因码（`health_scorer._heartbeat_state`）
- [x] 瞬时探活失败 / 并发占用保留原分，结构性失败与心跳过期置 0
- [x] 健康度跃迁结构化日志（`runtime_health_transition`）
- [x] 并发占用不进入 `probe_fail_count` 连败链（心跳落库 + 分类）
- [x] 0 分引擎强制重算恢复入口（`/admin/machine-health/{id}/recalc`）
- [x] 重注册成功/失败/触发原因码日志（不改幂等 upsert）
- [x] 单测覆盖分级矩阵、并发分类、恢复入口
- [x] 回归：`test_3969_health_scorer_threshold` / `test_5126_*` / `test_health_scorer`
- [x] A13 观测接入：健康跃迁 / 重算 / 重注册三事件 Prometheus Counter
- [x] A13 Traces/Profile 接入：`runtime.reregister.cycle` / `runtime.health.transition` / `runtime.health.compute` span + feature_profile 标签
