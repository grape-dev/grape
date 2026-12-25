# Plan: Issue #7965

## 设计要点
- kernel 仅使用标准库 `logging` / `json` / `time`，不 import `src.domains`。
- `_alias_hit_counts` 计数保持 O(1)；`_record_alias_hit` 组装 JSON 载荷（`ts` / `level` / `component="agent_roles"` / `alias` / `role` / `hit_count` / `message`）：首次命中（`hit_count == 1`）用 `log.info`，后续用 `log.debug`。
- `alias_hit_snapshot` 返回 `dict(_alias_hit_counts)` 拷贝；`alias_hit_total` 返回计数之和；`reset_alias_hits` 清空计数。
- health handler 内导入 kernel 函数，在 `/api/health` 响应中新增 `agent_roles_alias_hits` 与 `agent_roles_alias_total`，不改既有字段。

## 验证
- `python3 -m pytest tests/kernel/test_agent_roles.py tests/insight/test_health_agent_roles.py tests/api/test_health_capabilities_contract.py tests/insight -q`
- `python3 -m py_compile src/kernel/agent_roles.py src/domains/insight/routes/health.py`
- `python3 scripts/check-arch.py`