# Issue #6767 任务拆解（task）

| # | 任务 | 文件 | 状态 |
|---|------|------|------|
| 1 | 指纹库/归一化失败测试（红） | tests/insight/test_issue_6767_log_signatures.py | done |
| 2 | 归一化 + 指纹库读写 + 单窗判定 | src/domains/insight/observability/log_signatures.py | done |
| 3 | 指纹表 DDL | src/domains/insight/schema_ddl.py | done |
| 4 | 新装库登记 + 存量库注册式迁移 | src/api/db_setup.py | done |
| 5 | 表归属登记 | configs/table_ownership.json | done |
| 6 | 巡检循环接入 insight 进程 | src/api/server_tasks.py、loops.py | done |
| 7 | 相关测试回归 | tests/insight、tests/api | done |