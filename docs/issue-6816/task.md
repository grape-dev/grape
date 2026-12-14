# Task: Issue #6816

- [x] T1：新增 `scripts/migrations/011_channel_health_owner_last_ok.py`（幂等补列，复用平台 `TABLE`/`COLUMNS`）。
- [x] T2：`engine_wiring.run_startup_migration` 挂载 011（IM 连接，不走 should_skip；失败 warning 不阻断）。
- [x] T3：平台迁移 `channel_health_owner_last_ok.py` 盖章收口（表缺失/视图 → `NonOwnerObject`；`raise_on_guard=True`；post_check 不静默通过）。
- [x] T4：测试 `tests/runtime/im/test_issue_6816_channel_health_columns.py`（双后端补列、幂等、落库读回、盖章回归）。
- [x] T5：既有相关单测回归（channel health / engine_wiring / schema migration / migration reconcile）+ lint 门禁。
