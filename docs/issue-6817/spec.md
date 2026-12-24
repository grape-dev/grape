# Spec · Issue #6817 — 插件调用审计表读/写错库（分库形态恒 1146）

## 现象与根因

分库（三库拓扑）后，insight 进程的可观测模块
`src/domains/insight/observability/plugin_audit.py` 用 `session_manager` 的
**进程库连接**（即 grape_prod_insight 库）读/写 `grape_t_plugin_call_logs`。
该表归属 **mgmt**（`configs/table_ownership.json` tables 段），DDL 只由 mgmt
进程经 `db_setup.py::_NEW_TABLES` 建立；insight 库里没有它 →
`Table 'grape_prod_insight.grape_t_plugin_call_logs' doesn't exist`（1146，
约 36 条/小时），被 `except` 吞掉后审计面板/健康分统计长期返回空。

## 目标

五处访问点（ingest/query/stats/runtime_stats/cleanup）改走 mgmt 域路由连接；
1146 归零，统计接口恢复真实数据。

## 定案（方案 A：views 跨域只读 + 域路由连接）

- 表归属保持 **mgmt**（数据产出方 `plugin_exec.py::_audit` 在 mgmt，迁移归属需改账本+DDL，范围更大）。
- `configs/table_ownership.json` 的 `views` 段新增 `"grape_t_plugin_call_logs": ["insight"]`
  （登记 insight 侧跨域只读视图，代码侧不依赖视图，直接域路由连接）。
  建视图入口 = `scripts/domain_view_freshness.py --repair`：缺视图只补建
  `--create-missing-tables scripts/view_create_missing_allowlist.txt` 里登记的表（本表已登记），
  且仍受实例本地 `docs/weekly-11/view-allowlist.txt`（只减不增、仓内被 gitignore）约束。
  `scripts/sync_domain_views.py` 不读 `views` 段（表清单硬编码 `DEFAULT_SYNC_TABLES` +
  `GRAPE_SYNC_TABLES`/`--tables`），是手工应急工具，不是本表的部署入口。
- 连接原语：`db_registry.cursor_for("mgmt")`（单库/本域 → 进程主库；跨域有 DSN → 域连接；
  跨域缺 DSN → 抛 DomainUnavailable）。表名裸写（域连接已绑定该库，不带库前缀）。
- mgmt 连接不可用 → 一次 warning（含 `conn_facts` 的 route/target_db）+ 短路本次调用，
  **禁止回落进程库**（回落 = 把 1146 吞成空统计，静默数据丢失）。

## Out of Scope

不改表归属、不迁 DDL、不手工建表；不动 `plugin_exec.py` 写侧语义；不做错误日志限频聚合。
