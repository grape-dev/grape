# Task: Issue #6339

- [x] `TaskPendingReviewBody` 增 `scene_id` / `pr_number`（API-only）
- [x] 票据清单 `_pr_subscription_tickets` + 同 PR 归属鉴权 `_session_pr_ticket` / `_require_pr_review_scope`
- [x] 404 降级体 `_pr_ticket_not_found`（reason / pr_ticket_ids / fallback + 指引）
- [x] `_set_pr_pseudo_pending_review` 补 `body.pr_number` 一致性、`resolved_as/ticket_id/pr_number/scene_id`
- [x] 数字入口：body.pr_number 显式 / PR 订阅任务 `$PR_NUMBER` → `resolved_as=pr_number`
- [x] `event_pipeline` 注入 `GRAPE_PR_TICKET_ID`
- [x] `executor` env 白名单登记 `GRAPE_PR_TICKET_ID`
- [x] `help/api/11-issues.md`、`help/usage/agent-environment-variables.md` 口径同步
- [x] 测试：`tests/test_issue_3593_pr_pending_review.py`（三路径 / 归属 / 404 / 注入 / 文档）
- [x] 回归：`tests/runtime/test_issue_5246_pr_pseudo_pending_review.py` 全绿
- [x] 回归：`tests/test_issue_2695_pending_review_invalid_id.py` 全绿
- [x] `python3 -m py_compile` 通过