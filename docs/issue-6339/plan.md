# Plan: Issue #6339

## 改动点
| 模块 | 改动 |
|---|---|
| `src/domains/runtime/routes/issues.py` | `_pr_subscription_tickets` 票据清单；`_session_pr_ticket`/`_require_pr_review_scope` 同 PR 归属鉴权；`_pr_ticket_not_found` 404 降级体；`_set_pr_pseudo_pending_review` 补 `body.pr_number`、`resolved_as/ticket_id/pr_number/scene_id`；数字入口按 body.pr_number / PR 订阅任务解析 |
| `src/domains/runtime/issues_center.py` | `TaskPendingReviewBody` 增 `scene_id` / `pr_number`（API-only） |
| `src/domains/runtime/pipeline/event_pipeline.py` | `_inject_issue_pr_env` 注入 `GRAPE_PR_TICKET_ID` |
| `src/domains/runtime/agents/executor.py` | env 白名单显式登记 `GRAPE_PR_TICKET_ID` |
| `help/api/11-issues.md`、`help/usage/agent-environment-variables.md` | 三路径 + 降级口径 + 注入变量 |
| `tests/test_issue_3593_pr_pending_review.py` | 新增：三路径/归属/404 降级/注入/文档 |
| `tests/runtime/test_issue_5246_pr_pseudo_pending_review.py` | 测试夹具补最小 `managed_repos` 行（#5413 前置） |

## 关键决策
- 存储沿用 #5246 的 issue 表最小载体卡片行，不新增迁移/事件表；
- 归属鉴权只对 `session_key` 存在的会话生效，内部直调（无 `session_key`）保持兼容；
- 数字路径优先判 PR 订阅任务自身 PR，其次真实 Issue 路径，避免「PR 号恰等于真实卡片主键」误置；
- `GRAPE_PR_TICKET_ID` 走既有 `GRAPE_` 前缀透传，另在 `_ACP_CONTEXT_ENV_KEYS` 显式登记。

## 风险
- 数字链路回归 → 保留 #5246 现有分支，补 #5246 回归用例；
- 跨 PR 误写 → 同 PR 订阅任务 + 同一 PR 才放行，否则 403；
- 404 降级体字段不一致 → 统一 `reason/pr_ticket_ids/fallback`。