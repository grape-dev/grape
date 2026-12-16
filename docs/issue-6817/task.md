# Tasks · Issue #6817

1. ✅ `table_ownership.json` views 段登记 insight（tables 保持 mgmt）+ notes 登记（含建视图入口、检查器盲区）
2. ✅ `plugin_audit.py` 新增 `_mgmt_table()`（`cursor_for("mgmt")` + 域连接缺失/建不起来统一转 DomainUnavailable + 一次告警短路）
3. ✅ 五处访问点（ingest/query/stats 含 series/runtime_stats/cleanup）换域路由连接，SQL 语义不变
4. ✅ 新增 `tests/insight/test_plugin_audit_mgmt_route.py`（分库/缺 DSN/域连接不可用/序列块单独降级）
5. ✅ `scripts/view_create_missing_allowlist.txt` 登记本表（insight 只读视图的补建入口）
6. ✅ 回归 `test_obs_plugin_calls.py` 16 用例；check-arch PASS（`foreign_table_refs` 对本表失明，不作合规证据）
7. ✅ 分支提交（红/绿两段）→ push → 建 PR（base=dev-liufei）
