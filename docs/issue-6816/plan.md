# Plan: Issue #6816

## 根因
MySQL 分库拓扑下 `engine_wiring._connect` 在 `GRAPE_IM_DB_NAME != DEVOPS_DB_NAME` 时连独立 IM 库；平台迁移 202612110002 只跑平台库，IM 库的 `grape_t_channel_health` 只被 `CREATE TABLE IF NOT EXISTS`（对已存在表 no-op）触碰 → `owner_id` 永远补不上 → 全列读写恒 1054。

## 方案
1. `scripts/migrations/011_channel_health_owner_last_ok.py`：`ensure_owner_last_ok_columns(conn)`，先探列（SQLite `PRAGMA table_info` / MySQL `information_schema.COLUMNS`）再逐列 `ALTER`；列定义 import 平台迁移的 `TABLE`/`COLUMNS`（单一来源，防漂移）；表不在本库不建表（新库由建表 DDL 直带列）；失败 raise。
2. `engine_wiring.py`：`_MIGRATION_011_PATH` + `_load_migration_011()`（对齐 004/005），在 `run_startup_migration` 内对 IM 连接调用，**不走 should_skip**（本进程即该表读写方）；失败 warning 不阻断其余迁移。
3. 平台迁移 `channel_health_owner_last_ok.py`：表缺失/非基表 → 抛 `NonOwnerObject`（执行器跳过不盖章）；`_ensure_column` 传 `raise_on_guard=True`；`verify_owner_last_ok_columns` 表缺失/视图同样抛 `NonOwnerObject`。沿用 202612110002，不新增 12 位号。

## 测试 seam
- 公开 seam：`engine_wiring.run_startup_migration(db_path)`（启动链端到端）+ `ensure_owner_last_ok_columns(conn)`（双后端探列/ALTER）+ 平台迁移 `add/verify` 函数（盖章语义）。
- 测试：`tests/runtime/im/test_issue_6816_channel_health_columns.py`（启动链补列幂等、落库读回、MySQL fake 探列分支、NonOwnerObject/raise_on_guard/post_check 回归）。

## 风险
- MySQL ALTER 锁：`ADD COLUMN` 走 INSTANT/INPLACE，单列小表，复用既有 DDL 安全带语义（011 直发 ALTER，列定义 VARCHAR/DOUBLE 无 TEXT 默认值限制）。
- 盖章语义改动波及面：仅 202612110002 一条迁移，`raise_on_guard` 不改全局默认。
