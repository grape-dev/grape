# Issue #7549 Task

- [x] T1 新增 `pr_read_ledger.py` 台账/退避/恢复/重置/指标
- [x] T2 新表 DDL + 迁移 202612190005 + table_ownership 登记
- [x] T3 `get_pull` / `list_pull_comments` 读路径接入（asc/desc 一致）
- [x] T4 既有 reset 路由清理 PR 读台账（支持 `pr_number`）
- [x] T5 测试：`tests/runtime/test_issue_7549_pr_read_ledger.py`
- [x] T6 指标注册与复算断言