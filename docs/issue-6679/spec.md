# Issue #6679 需求文档（spec）

> 来源：Issue #6679 正文与 issue agent Spec 评论（spec-ready / P0）。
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

SQLite 接受字面量默认值，故单库不受影响，仅 MySQL fresh 3DB 复现。

## 目标

- fresh 3 库 / MySQL 8.0 添加安装机成功，返回一次性 bootstrap command；
- 排队安装记录插入不再 1364；
- 消除「源 DDL 有 TEXT 默认值 → MySQL 翻译后无默认值 → 省略列 INSERT 失败」这一类契约不一致；
- SQLite 单库零回归。

## In Scope

- P1 根修：`mysql_compat._translate_create_table` 将 TEXT 字面量 DEFAULT 翻译为 MySQL 表达式
  `DEFAULT ('...')` / `DEFAULT (<n>)`（与既有 ALTER ADD/MODIFY 路径同口径），不再剥除。
  翻译后 fresh schema 的列带默认值，`routes/install.py` 既有的「省略 NOT NULL 列」INSERT
  在 MySQL 上与 SQLite 行为一致，无需逐条 INSERT 补列。
- 测试：翻译层单测 + 安装机池 DDL 断言；MySQL fresh-schema 门禁用例（需 MySQL）。

## Out of Scope

- #6562（GRAPE_AUTH_READY）相关内容，不混入本改动。
- 全仓 INSERT 审计作为唯一方案；不单独采用「去 NOT NULL」弱化约束。

## Acceptance

- [ ] fresh 3 库 / MySQL 8.0 添加安装机成功；
- [ ] hosts 四列与 records 四列在 MySQL 中有默认值或 INSERT 显式提供；
- [ ] 排队一次安装任务不报 1364；
- [ ] SQLite 单库零回归；
- [ ] 新增 MySQL fresh-schema 集成测试（不以 SQLite 单测替代）。