# Plan · Issue #6817

## 改动面

| 文件 | 改动 |
|---|---|
| `configs/table_ownership.json` | views 段登记 `"grape_t_plugin_call_logs": ["insight"]`（tables 保持 mgmt） |
| `configs/table_ownership_notes.md` | 登记裁决依据、建视图入口与检查器盲区 |
| `scripts/view_create_missing_allowlist.txt` | 登记本表，作为 `domain_view_freshness.py --repair` 补建 insight 只读视图的入口 |
| `src/domains/insight/observability/plugin_audit.py` | 新增 `_mgmt_table()` 辅助：统一经 `db_registry.cursor_for("mgmt", write=...)` 取游标（表名用 `_TABLE` 常量拼进 SQL）；域连接取不到（缺 DSN → DomainUnavailable，连接失败 → RuntimeError 统一转 DomainUnavailable）→ 一次告警短路。五处访问点换用该辅助，SQL/脱敏/dedup 语义不变，无 `DELETE ... LIMIT` |
| `tests/insight/test_plugin_audit_mgmt_route.py` | 分库形态（路由到独立 mgmt 连接）+ 缺 DSN / 域连接不可用降级 + 序列块单独降级 |

## 测试 seam（公开接口）

`plugin_audit.ingest/query/stats/runtime_stats/cleanup` —— 分库下命中 mgmt 域连接、
不可用时空结构不抛错；单库形态由既有 `test_obs_plugin_calls.py` 全量回归。

## 验收口径

- 单测：`tests/insight/test_plugin_audit_mgmt_route.py`（8 用例）+
  `tests/insight/test_obs_plugin_calls.py`（16 用例）全绿。
- `scripts/check-arch.py` PASS（R8 无新增）。
- ⚠️ `foreign_table_refs.py --check` 的输出**不作**本表归属合规的证据：该检查器按
  `FROM/JOIN <字面表名>` 统计，本模块把表名放在 `_TABLE` 常量里拼进 f-string，正则不命中——
  基线里的「10 → 0」是正则失效，不是引用清零（去掉 views 段重跑输出逐字相同）。
  该表跨域读写的约束改由「一律经 `db_registry` mgmt 域路由连接」的约定承担（模块注释 +
  `configs/table_ownership_notes.md` 登记段）。
- 归属自洽：`owner_map()["grape_t_plugin_call_logs"] == "mgmt"`、views 含 insight、
  DDL 仍在 `db_setup.py::_NEW_TABLES`。
