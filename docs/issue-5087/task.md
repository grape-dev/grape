# Task: Issue #5087

- [x] 梳理列表/详情状态数据链（均读 `issue.status`，失败列 `statuses=failed`）
- [x] 新增失败终态回填 `reconcile_failed_issue_statuses`（同口径、幂等、分块）
- [x] sweeper 事件循环接入回填，实现存量自愈
- [x] 新增测试：历史失败回填、多节点在跑不误判、重派恢复、审计事件不误判、列表/详情一致
- [x] 回归既有 #4238 失败态测试
