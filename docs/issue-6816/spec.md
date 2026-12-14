# Spec: Issue #6816 — grape_t_channel_health 存量库幂等补 owner_id/last_ok_at

来源：Issue 评论 Spec（id 210125151，issue agent 二次判定 go）；本文件为入库副本，口径以 Issue 为准。

## Objective
- 存量 `grape_t_channel_health` 在 IM 引擎实际读写的库上幂等补齐 `owner_id` / `last_ok_at`，load/persist 摆脱 MySQL 1054，恢复健康态落库与跨主控可见。
- 平台迁移 `202612110002` 收口「表缺失/非基表/域守卫跳过仍盖章」的静默路径：列没补 → 不盖章 → 下次启动重试。

## Scope
- In：`scripts/migrations/011_channel_health_owner_last_ok.py`（IM 侧幂等补列，列定义复用平台迁移 `TABLE`/`COLUMNS`）；`engine_wiring.run_startup_migration` 挂载 011（跑在 IM 引擎连接上，不走 `should_skip`）；平台迁移 `channel_health_owner_last_ok.py` 盖章语义收口；双后端补列与盖章回归测试。
- Out：不改 `table_ownership.json`、`_COLUMNS`、`_CHANNEL_HEALTH_DDL`；不新增 12 位平台迁移号；不做同类表体检与 1054 限频（另立单）。

## Acceptance Criteria
- [x] 存量缺列库在 IM 启动后具备 `owner_id`/`last_ok_at`；重复启动不重复 ALTER（幂等）。
- [x] `load()`/`upsert()` 不再 1054；暂停 → 重开连接 → 仍 paused（落库读回）。
- [x] SQLite（PRAGMA）与 MySQL（information_schema）双后端补列单测通过。
- [x] 补列命中 IM 引擎连接（`run_startup_migration` 的 conn 即 `_connect` 返回的 IM 连接），不被平台域守卫挡掉；011 对不在本库的表不建表（不在非 owner 库造副本）。
- [x] `202612110002` 表缺失/视图 → `NonOwnerObject`（执行器跳过不盖章）；域守卫跳过 → `raise_on_guard=True` 拒绝静默；post_check 表缺失不再 `return` 静默通过；回归用例覆盖「列没补 → 不盖章 → 下次重试」。
- [x] 补列失败可观测（warning 日志 + 返回值），不阻断启动链其余迁移；既有渠道健康单测全绿。
