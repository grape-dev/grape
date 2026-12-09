# Task: Issue #6197

- [x] 伪 id 分支补鉴权：`agent_type ∈ devops 白名单` + `REVIEW_ACTION` scope（与数字链路同口径）
- [x] 无法映射的结构化 404：`reason=pr_subscription_not_found` + `hint` 替代入口（PR 评论承载）
- [x] QA v3 SKILL/runbook：PR 无关联 Issue 场景 Medium 级仍用 `$GRAPE_ISSUE_ID` 置 pending-review
- [x] QA v2 runbook：Issue #528 降级只覆盖 A2A，不覆盖审核点
- [x] `help/api/11-issues.md` 与 `docs/openapi/11-issues.md` 同步伪 id 契约 + 404 替代入口，恢复字节一致
- [x] 新回归 `tests/runtime/test_issue_6197_pr_subscription_pending_review.py`（8 用例）
- [x] 回归 `test_issue_5246_pr_pseudo_pending_review.py` / `test_issue_2695_pending_review_invalid_id.py`
- [x] `make lint`、`python3 scripts/check-arch.py` 通过