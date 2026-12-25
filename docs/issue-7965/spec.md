# Spec: Issue #7965 — M1-A2 to_role 别名命中计数可观测性出口

## Objective
在 A1（#7856）已交付的 `src/kernel/agent_roles.py` `_record_alias_hit` 基础上，补齐别名命中计数的可观测性出口（快照 / 总数 / 清零 + 结构化 JSON 日志 + health 暴露），作为后续 B1/B2 角色化改造的安全网。

## Scope
### In Scope
- `src/kernel/agent_roles.py`：新增 `alias_hit_snapshot()`、`alias_hit_total()`、`reset_alias_hits_for_tests()`（测试专用，生产不调用）；`_record_alias_hit` 输出结构化日志（首次 INFO、后续 DEBUG）并累加别名命中计数。
- `src/kernel/agent_role_metrics.py`：`grape_agent_roles_alias_hits_total{alias,role}` Prometheus Counter 与 `install(registry)`（按 registry 缓存，inc 遍历全部已安装实例）。
- `src/domains/insight/observability/__init__.py`：把别名命中计数器注册进 `/metrics` 的 registry。
- `src/domains/insight/routes/health.py`：`/api/health` 新增 `agent_roles_alias_hits` 与 `agent_roles_alias_total` 两个顶层字段。
- 扩展 `tests/kernel/test_agent_roles.py`，新增 `tests/insight/test_health_agent_roles.py`。

### Out of Scope
- DB 写入值 / SQL / API 入出参 / registry / locales / 前端 / 阶段矩阵。
- insight 域 `_NODE_KIND_ALIASES`。
- 新建独立 metrics 端点或改动既有 health 字段语义。

## Acceptance Criteria
- [x] R1 `alias_hit_snapshot()` 返回拷贝，修改返回值不影响内部状态。
- [x] R2 `alias_hit_total()` 等于所有计数之和。
- [x] R3 `reset_alias_hits_for_tests()` 清零后 `to_role("vod")` 计数归 1。该函数仅测试使用，只清进程内快照；Prometheus `/metrics` Counter 单调累计不回退，生产不调用 reset，因此两出口口径差异仅限测试。
- [x] R4 首次命中 `log.info`，同 alias 第二次命中 `log.debug`，日志含 `component/alias/role/hit_count`。
- [x] R5 `GET /api/health` 返回 `agent_roles_alias_hits` 与 `agent_roles_alias_total`。
- [x] R6 既有测试断言不改且全绿。
- [x] R7 `src/kernel/agent_roles.py` 不 import `src.domains`。