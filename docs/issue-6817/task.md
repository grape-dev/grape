# Tasks · Issue #6817

1. ✅ `table_ownership.json` views 段声明 insight（tables 保持 mgmt）+ notes 登记
2. ✅ `plugin_audit.py` 新增 `_mgmt_table()`（route_of/connection_for/cursor_for + 一次告警短路）
3. ✅ 五处访问点（ingest/query/stats 含 series/runtime_stats/cleanup）换域路由连接，SQL 语义不变
4. ✅ 新增 `tests/insight/test_plugin_audit_mgmt_route.py`（分库/qualifier/不可用降级）
5. ✅ 回归 `test_obs_plugin_calls.py` 16 用例；check-arch PASS、foreign_table_refs 无新增
6. ✅ 分支提交（红/绿两段）→ push → 建 PR（base=dev-liufei）
