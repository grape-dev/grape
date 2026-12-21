# Task Breakdown: Issue #2075

- [x] T1 新增独立终结表 `grape_t_folded_terminal`（DDL + 启动建表迁移 + table_ownership 登记），与 `grape_t_pr_issue_auto_close` 分表。
- [x] T2 实现折叠反查、merged 复核、幂等终结与干跑。
- [x] T3 merge 事件接线：`pull_request_merged` 先终结折叠单，再走关联 Issue 自动关闭。
- [x] T4 A2A 派发守卫：webhook / `run_a2a_dispatch` / redispatch。
- [x] T5 coding 5b.4「已折叠终结」回报消费（`complete_task`，无 event_seq 同样生效）。
- [x] T6 回归测试：merge 终结、兜底、幂等、普通 PR 不变、否定语义不终结。
- [x] T7 自审查 + 敏感信息增量扫描 + 提交 PR。