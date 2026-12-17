# Issue #6679 方案设计（plan）

Spec 的关键设计决策是「A+B 组合」：A = `routes/install.py` 两处 INSERT 显式补列（跨库立即恢复），
B = 翻译层根修（修根因）。本改动两条都落地，并补上 Spec 的存量库迁移、版本分流与启动自检。

## 1. 根修（B）：翻译层按服务端能力保留 TEXT 默认值

`kernel/mysql_compat._translate_create_table` 原先把 `TEXT NOT NULL DEFAULT '<lit>'` 剥成
`TEXT NOT NULL`，制造「NOT NULL 无默认值」列。默认值形态随服务端能力分流（`text_default_mode`）：

| 服务端 | 形态 | 翻译结果 |
|--------|------|----------|
| MySQL ≥ 8.0.13 | expression | `TEXT NOT NULL DEFAULT ('devbox')` |
| MariaDB ≥ 10.2.1 | literal | `TEXT NOT NULL DEFAULT 'devbox'` |
| 更早版本 | strip | `TEXT NOT NULL`（回退到原行为，靠 A 兜底） |

表达式形态自 MySQL 8.0.13 才有（d105 演练实测：更早版本上包装形态仍 1064，最终以剥除
DEFAULT 通过）；MariaDB 10.2.1 起接受字面量形态。形态由握手版本决定：`_pymysql_connect`
在每条连接建立时 `set_server_version()`，拿不到版本时按现代默认（expression）。
`ALTER TABLE ... ADD/MODIFY` 的 TEXT 默认值走同一口径。

带括号的表达式默认值（如 `DEFAULT (datetime('now'))`）保持原样，翻译为
`DEFAULT (CAST(NOW() AS CHAR))`，不经上述分流。

字面量与数字哨兵（D105 `TEXT DEFAULT 0`）合并为同一条列级正则，不再分两条分支各重建一次
列定义；数字哨兵按字符串给值（`DEFAULT ('0')`），与 TEXT 列语义一致。

## 2. 方案 A：`routes/install.py` 两处 INSERT 显式补列

`create_install_host` 补 `platform/last_install_at/last_error/last_server_url`，
`_queue_install_record` 补 `failure_reason/log_excerpt/dispatched_at/finished_at`。
取值取自 DDL 的同名默认值（`platform` 用 `schema_ddl.INSTALL_HOST_DEFAULT_PLATFORM`，
单一真源），SQLite 与 MySQL 行为零差异。A 覆盖「服务端不支持 TEXT 默认值」的部署形态。

## 3. 存量库补默认值迁移（Skill/Spec 的 In Scope）

`CREATE TABLE IF NOT EXISTS` 对已存在的表是 no-op，改翻译救不了存量库。新增注册式迁移
`202612170001`（`domains/mgmt/migrations/install_pool_text_defaults.py`）：

- 列集合**从源 DDL 解析**（`TEXT` 族列 + 字面量/数字默认值），不在此复述字面量；
- 只补「NOT NULL 且 `COLUMN_DEFAULT` 为 NULL」的列，`MODIFY <col> <COLUMN_TYPE> NOT NULL DEFAULT ...`
  （8.0.46 实测：TEXT 列上 `ALTER COLUMN ... SET DEFAULT (...)` 报 1101）；
- 幂等：已有默认值跳过；strip 形态服务端无法承载默认值 → 跳过并告警，由 A 兜底；
- post_check：源 DDL 有默认值的 NOT NULL 列仍无默认值 → 不盖章、下次启动重试。

## 4. 启动/CI 自检（Spec 的防御项）

- `kernel/ddl_safety.warn_missing_declared_defaults(c, table, ddl)`：源 DDL 声明了默认值、
  库里 `IS_NULLABLE='NO'` 且 `COLUMN_DEFAULT IS NULL` → WARN 并返回列名；SQLite 后端直接跳过。
  同时修掉 `table_info_rows` 在裸 pymysql 游标上的 `execute(...).fetchall()` 误判（原本静默返回
  空列表 = 表被判缺失）。
- `db_setup.verify_migration_targets`（每次启动、覆盖已盖章历史库）新增 mgmt 分支调用
  `verify_install_pool_text_defaults()`，让「迁移空转盖章 + 列无默认值」进启动日志。
- CI：门禁用例断言自检在旧形态下报出漂移、迁移后为空。

## 5. 测试

- `tests/kernel/test_mysql_compat.py`：三种形态的翻译矩阵（expression/literal/strip）、
  版本判定矩阵（8.0.46/8.0.13/8.0.12/5.7.44/MariaDB 10.11.6/10.1.48/未知，另含
  `8.0.46-0ubuntu0.22.04.4`、`8.0.36-0ubuntu0.22.04.1` 等发行版版本串）、
  `ALTER ADD COLUMN` 同口径、数字哨兵按字符串给值。版本号只取字符串首段（MariaDB 先剥
  `5.5.5-` 兼容前缀），避免把发行版后缀里的 `0.22.04` 当成版本号。
- `tests/api/test_issue_6679_mysql_install_pool_defaults.py`（`GRAPE_GATE_TEST=1`）：
  fresh 建表带默认值 + 省略/显式列 INSERT；存量库（strip 形态建表）复现 1364 → 自检报漂移
  → 迁移回填 → 省列 INSERT 成功 → 二次运行幂等。
- `tests/mgmt/test_install_pool.py`：SQLite 零回归。

## 6. 实测证据（MySQL 8.0.46，严格模式）

- fresh：`init_database()` 建全库后 `create_install_host` 返回 bootstrap command；
  `_queue_install_record` 落库（省略列取到 `''`），均无 1364。
- 存量库：strip 形态建表 → 省列 INSERT 1364 → 自检报出 14 列 → 迁移回填 → 省列 INSERT
  成功且 `platform='devbox'` → 自检为空。
- 门禁用例：`GRAPE_GATE_TEST=1 ... pytest tests/api/test_issue_6679_mysql_install_pool_defaults.py`
  → 8 passed @ 8.0.46。发行版版本串 `8.0.46-0ubuntu0.22.04.4` 曾被旧解析误判为 strip，
  修复后单测矩阵判定为 expression，`translate_sql` 复现为
  `x TEXT NOT NULL DEFAULT ('a')`、`y TEXT DEFAULT ('0')`；本会话无 MySQL 实例，门禁未复跑。

## 7. 残余风险

- MariaDB 版本矩阵只有单元级判定（literal 形态不产出表达式语法），未在真实 MariaDB 上建表验证；
  MariaDB 不支持的部分 DDL（函数索引等）另有既有 schema 分支处理，与本改动无关。