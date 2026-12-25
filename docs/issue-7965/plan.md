# Plan: Issue #7965

## 设计要点
- kernel 仅使用标准库 `logging` / `threading`，不 import `src.domains`。
- `_alias_hit_counts` 计数保持 O(1) 且用 `threading.Lock` 保护读改写/快照/求和/清零；`_record_alias_hit` 通过 `logging extra` 输出 `alias` / `role` / `hit_count`（由 `_JsonFormatter._EXTRA_FIELDS` 提升为顶层字段），首次命中（`hit_count == 1`）用 `log.info`，后续用 `log.debug`；DEBUG 未开启时跳过载荷构造。同时累加 `grape_agent_roles_alias_hits_total{alias,role}` Prometheus Counter。
- `alias_hit_snapshot` 返回 `dict(_alias_hit_counts)` 拷贝；`alias_hit_total` 返回计数之和；`reset_alias_hits_for_tests` 仅测试使用（生产不调用），清空进程内计数但不回退 Prometheus Counter 单调累计值。
- health handler 内导入 kernel 函数，单次快照派生 `agent_roles_alias_hits` 与 `agent_roles_alias_total`，不改既有字段。

## 验证
- `python3 -m pytest tests/kernel/test_agent_roles.py tests/insight/test_health_agent_roles.py tests/api/test_health_capabilities_contract.py tests/insight -q`
- `python3 -m py_compile src/kernel/agent_roles.py src/domains/insight/routes/health.py`
- `python3 scripts/check-arch.py`