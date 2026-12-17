# Issue #6679 任务拆解（task）

| # | 任务 | 文件 | 状态 |
|---|------|------|------|
| 1 | 根修：TEXT 默认值翻译为表达式 | src/kernel/mysql_compat.py | done |
| 2 | 翻译层单测更新 + 安装机池 DDL 断言 | tests/kernel/test_mysql_compat.py | done |
| 3 | MySQL fresh-schema 门禁用例 | tests/api/test_issue_6679_mysql_install_pool_defaults.py | done（需 MySQL，本机 skip） |
| 4 | SQLite 零回归 | tests/mgmt/test_install_pool.py | done |
| 5 | 存量库补默认值迁移 | （后续项，本改动不展开） | deferred |