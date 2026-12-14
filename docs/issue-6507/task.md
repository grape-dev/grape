# Tasks: Issue #6507

1. [x] 代码线索考察：`runtime_recover_orphans` / `sweep_no_session` / `failure_info` / `_cascade_event_terminal` / 相关测试。
2. [x] 红：更新无会话测试为新语义（超阈值 failed + 专用归因；阈值内不判死），先在基线上确认变红。
3. [x] 绿：新增失败归因常量与文案；routes 无会话分支首轮判死；sweeper 去除回队重试；级联终态透传 error_type。
4. [x] 回归：`test_3353` / `test_issue_1750` / `test_recover_orphans_optimization` 全通过；`make lint`、`check-arch.py` 通过。
5. [x] 自审查（5 轴 + pre-pr 增量检查）→ 建 PR（base=weekly-mys）→ Issue 评论 → A2A QA。