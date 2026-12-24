# Issue #6679 任务拆解（task）

| # | 任务 | 文件 | 状态 |
|---|------|------|------|
| 1 | 根修：TEXT 默认值按服务端形态翻译（expression/literal/strip）+ 合并列级正则 | src/kernel/mysql_compat.py | done |
| 2 | 方案 A：两处 INSERT 显式补 NOT NULL TEXT 列 | src/domains/mgmt/routes/install.py、schema_ddl.py | done |
| 3 | 存量库补默认值迁移 202612170001（幂等 + post_check） | src/domains/mgmt/migrations/install_pool_text_defaults.py、src/api/db_setup.py | done |
| 4 | 启动自检（源 DDL × 实际列结构） | src/kernel/ddl_safety.py、src/api/db_setup.py | done |
| 5 | 翻译层单测：三形态矩阵 + 版本判定矩阵（含 Ubuntu 发行版版本串） | tests/kernel/test_mysql_compat.py | done |
| 6 | MySQL 门禁用例：fresh + 存量库升级链路 | tests/api/test_issue_6679_mysql_install_pool_defaults.py | done（8 passed @ MySQL 8.0.46；发行版串解析修复后本会话无 MySQL 实例，未复跑门禁） |
| 7 | SQLite 零回归 | tests/mgmt/test_install_pool.py 等 | done |