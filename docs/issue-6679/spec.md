# Issue #6679 需求文档（spec）

> 来源：Issue #6679 正文与 issue agent Spec 评论（spec-ready / P0，comment 209371653）。
> 基线快照 `dev-liufei@bb7b4cdde9`（target_base_sha=bb7b4cdde9db78fbef583eebdf19f0cdc2dfbd01）。

## 问题

fresh 3 库 / MySQL 环境下「安装机池 → 添加安装机」返回 500：

```text
pymysql.err.OperationalError: (1364, "Field 'platform' doesn't have a default value")
```

根因链：

1. 源 DDL（`schema_ddl._INSTALL_HOSTS_DDL` / `_INSTALL_RECORDS_DDL`）为
   SQLite 风格 `TEXT NOT NULL DEFAULT '<literal>'`。
2. MySQL 不接受 TEXT 系列列的字面量默认值（1101）。
3. `kernel/mysql_compat._translate_create_table` 把字面量 DEFAULT 剥掉，**仍保留 NOT NULL**，
   列因此「既无默认值、又不允许 NULL」。
4. `routes/install.py` 的 `create_install_host` 只 INSERT 四列、`_queue_install_record` 只
   INSERT 七列，省略这些列 → 严格模式 1364 → 500。

SQLite 接受字面量默认值，故单库不受影响，仅 MySQL fresh 3DB 复现。存量 MySQL 库（表已按
旧翻译建出）不受建表修复影响：`CREATE TABLE IF NOT EXISTS` 是 no-op，省略列的 INSERT 照样 1364。

## 目标

- fresh 3 库 / MySQL 8.0 添加安装机成功，返回一次性 bootstrap command；
- 排队安装记录插入不再 1364；
- 存量 MySQL 部署升级后同样恢复（不依赖人工 ALTER）；
- 消除「源 DDL 有 TEXT 默认值 → MySQL 翻译后无默认值 → 省略列 INSERT 失败」这一类契约不一致；
- SQLite 单库零回归。

## In Scope（Spec 关键决策「A+B 组合」）

- **A（跨库立即恢复）**：`routes/install.py` 两处 INSERT 显式补齐 NOT NULL TEXT 列
  （hosts：`platform/last_install_at/last_error/last_server_url`；
  records：`failure_reason/log_excerpt/dispatched_at/finished_at`），取值与源 DDL 默认值一致。
- **B（根修）**：`mysql_compat._translate_create_table` 将 TEXT 字面量默认值按服务端能力翻译：
  MySQL ≥ 8.0.13 用表达式 `DEFAULT ('...')`；MariaDB ≥ 10.2.1 用字面量 `DEFAULT '...'`；
  更早版本回退剥除（A 兜底）。`ALTER ADD/MODIFY` 同口径。
- **存量库迁移**：新增注册式迁移 `202612170001`，按源 DDL 回填两表缺失的 TEXT 默认值，
  幂等 + post_check。
- **防御自检**：启动期（`verify_migration_targets`）与 CI 都校验「源 DDL 有默认值 ×
  MySQL 列 `COLUMN_DEFAULT IS NULL` 且 `IS_NULLABLE='NO'`」，命中即告警。
- **测试**：翻译层单测（三形态 + 版本矩阵）、MySQL 门禁用例（fresh + 存量库升级链路）。

## Out of Scope

- #6562（GRAPE_AUTH_READY）相关内容，不混入本改动。
- 全仓 INSERT 审计作为唯一方案；不单独采用「去 NOT NULL」弱化约束。
- 真实 MariaDB/MariaDB 版本矩阵的实例级演练（形态判定有单测，实例未备）。

## Acceptance

- [x] fresh 3 库 / MySQL 8.0 添加安装机成功，返回 bootstrap command；
- [x] hosts 四列与 records 四列在 MySQL 中有默认值，且 INSERT 显式提供；
- [x] 排队一次安装任务不报 1364；
- [x] 存量库（旧翻译建表）升级后省列 INSERT 不报 1364（迁移回填）；
- [x] SQLite 单库零回归；
- [x] MySQL fresh-schema / 存量升级门禁用例（8.0.46 实跑 8 passed；发行版串解析修复后本会话无 MySQL 实例，未复跑）；
- [x] 版本分流覆盖 MySQL 8.0.46 与判定级旧版本/MariaDB 矩阵（含 Ubuntu 发行版版本串；实例级旧版演练未备）。