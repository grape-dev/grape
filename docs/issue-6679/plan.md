# Issue #6679 方案设计（plan）

## 1. 根修：翻译层保留 TEXT 默认值（方案 B）

`kernel/mysql_compat._translate_create_table` 现有逻辑把 `TEXT NOT NULL DEFAULT '<lit>'`
剥成 `TEXT NOT NULL`，制造「NOT NULL 无默认值」列。改为翻译为 MySQL 表达式默认值：

| 源 DDL | 旧翻译 | 新翻译 |
|--------|--------|--------|
| `TEXT NOT NULL DEFAULT 'devbox'` | `TEXT NOT NULL` | `TEXT NOT NULL DEFAULT ('devbox')` |
| `TEXT DEFAULT '{}'` | `TEXT` | `TEXT DEFAULT ('{}')` |
| `TEXT DEFAULT 0` | `TEXT` | `TEXT DEFAULT (0)` |

表达式形式与既有的 `ALTER TABLE ... ADD/MODIFY ... DEFAULT '<lit>'` 路径同一口径
（`DEFAULT ('<lit>')`），保留默认值语义，省略列不再 1364。带括号的表达式默认值
（如 `DEFAULT (datetime('now'))`）保持原样，不重复处理。

## 2. 为何不做 INSERT 逐列补齐（方案 A 让位于根修）

Issue 的 P0 建议在 `create_install_host` / `_queue_install_record` 显式补列。根修后
fresh schema 的 TEXT 列已带默认值，省略列的 INSERT 与 SQLite 行为一致，逐列补齐只是
对翻译缺陷的绕行，且会在每个新 INSERT 上重复维护列清单。故以翻译层根修为准，
`routes/install.py` 不改动；验收项「列有默认值**或** INSERT 显式提供」由前者满足。

> 存量库（改造前已建表）不受 `CREATE TABLE IF NOT EXISTS` 影响：Issue 正文的临时
> ALTER 已覆盖 devlatest；重建环境由本修复自动获得默认值。存量库批量补默认值迁移
> 作为后续项，不在本改动展开（避免与在途 install 域 PR 同文件竞争）。

## 3. 测试

- `tests/kernel/test_mysql_compat.py`：字面量/数字默认值翻译断言更新为表达式形式；
  新增对 `_INSTALL_HOSTS_DDL` / `_INSTALL_RECORDS_DDL` 的翻译断言（八列都带默认值，
  且无残留「TEXT NOT NULL 无 DEFAULT」列）。
- `tests/api/test_issue_6679_mysql_install_pool_defaults.py`（需 `GRAPE_GATE_TEST=1`）：
  MySQL scratch 库冷建两表，校验列默认值存在、省略列 INSERT 成功、显式补列 INSERT 成功。
- `tests/mgmt/test_install_pool.py`：SQLite 零回归（既有用例）。

## 4. 风险

- 表达式默认值需 MySQL 8.0.13+；仓库既有 ALTER 路径已按此口径实现，目标环境为
  MySQL 8.0.46。旧版 MySQL / MariaDB 若有部署需求，需后续按版本分流（超出本 Issue 范围）。