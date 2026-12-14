# Plan · Issue #6817

## 改动面

| 文件 | 改动 |
|---|---|
| `configs/table_ownership.json` | views 段声明 `"grape_t_plugin_call_logs": ["insight"]`（tables 保持 mgmt） |
| `configs/table_ownership_notes.md` | 登记裁决依据 |
| `src/domains/insight/observability/plugin_audit.py` | 新增 `_mgmt_table()` 辅助：`db_registry.route_of("mgmt")` → domain 时经 `connection_for` 取限定表名；统一经 `cursor_for("mgmt", write=...)` 取游标；不可用 → 一次告警短路。五处访问点换用该辅助，SQL/脱敏/dedup 语义不变，无 `DELETE ... LIMIT` |
| `tests/insight/test_plugin_audit_mgmt_route.py` | 分库形态（路由到独立 mgmt 连接）+ 缺 DSN 降级 + qualifier 路径 |

## 测试 seam（公开接口）

`plugin_audit.ingest/query/stats/runtime_stats/cleanup` —— 分库下命中 mgmt 域连接、
不可用时空结构不抛错；单库形态由既有 `test_obs_plugin_calls.py` 全量回归。

## 验收口径

- 单测：`tests/insight/test_plugin_audit_mgmt_route.py`（6 用例）+
  `tests/insight/test_obs_plugin_calls.py`（16 用例）全绿。
- `scripts/check-arch.py` PASS（R8 无新增）；`foreign_table_refs.py --check`
  对 `grape_t_plugin_call_logs←insight` 10 → 0（其余 4 项为基线既有，非本次引入）。
- 归属自洽：`owner_map()["grape_t_plugin_call_logs"] == "mgmt"`、views 含 insight、
  DDL 仍在 `db_setup.py::_NEW_TABLES`。
