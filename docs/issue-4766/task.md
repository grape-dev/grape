# Task: Issue #4766

- [x] guardian v3 / guardian v2 SKILL.md 主入口：置点载体按 `$GRAPE_PR_TICKET_ID` 分派（PR-only 用 `$PR_NUMBER`，真实 Issue 用卡片 id），删除 `$GRAPE_ISSUE_ID` 伪 id 说法
- [x] guardian v3 / guardian v2 runbook：Step 6b / Step 4b 按载体分派，置点响应 `issue_id` 供 `review-pass`/`review-reject` 续接
- [x] guardian v3 / guardian v2 主入口与 runbook：`review-pass`/`review-reject` 必带 `--issue_id`；`PLACED_ISSUE_ID` 仅同轮快捷值，下一轮按 `$GRAPE_PR_TICKET_ID` 用 `status get` 或 `$GRAPE_ISSUE_ID`/`detail` 重新解析续接 id
- [x] qa-cli runbook：置点按 `$GRAPE_PR_TICKET_ID` 分派，PR-only 用 `$PR_NUMBER`、真实 Issue 用 `$ISSUE_ID`；置点响应 `issue_id` 续接
- [x] qa-cli SKILL env 表：补 `GRAPE_PR_TICKET_ID`，标注 `GRAPE_ISSUE_ID` PR-only 不注入
- [x] qa-cli `grape-cli-reference.md`、grape-skill-validator `validator-runbook.md`：补 PR-only 置点/续接分支
- [x] 回归测试：三份 runbook（含 validator）+ 两个技能主入口的置点载体守卫；qa-cli runbook/reference 与 validator 的下一轮续接 id 解析守卫（删去与 #3593/#528 重复的 env 契约断言）
- [x] `tests/runtime/test_issue_3593_pr_pending_review.py`、`test_issue_6197_pr_subscription_pending_review.py` 保持绿