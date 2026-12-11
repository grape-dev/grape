# Spec: Issue #6339 — reland #3593 pending-review 支持 PR 订阅场景（PR 票据 id / PR 维度审核点 + 降级指引）

## 问题
在 #5246（commit `ef21aeaf7ea4`，已在目标分支 `weekly-mys`）已落地 PR 伪 id `#pr_<num>_<scene>`、
审核点载体卡片、detail/status/pipeline 读回 `pending_review` 的基础上，本单只补相对 #3593 的剩余 delta：
PR 号纯数字路径、body 显式 `pr_number`、同 PR 订阅任务归属鉴权、404 降级体、派发侧 `GRAPE_PR_TICKET_ID` 注入。

## 目标
- PR 票据 id / PR 号纯数字（`resolved_as=pr_number`，CLI 用 `$PR_NUMBER`）/ body 显式 `pr_number`
  三条路径在「PR 订阅任务 + 同一 PR」下可受理，真实 Issue 数字链路不回归；
- 跨 PR / 真实 Issue 任务使用 PR 维度 → 403；
- 无法承载 → 404 降级体 `detail{reason,pr_ticket_ids,fallback}` + 官方降级指引；
- 派发侧注入 `GRAPE_PR_TICKET_ID`，executor env 白名单与 `help/api/11-issues.md`、`help/usage/agent-environment-variables.md` 口径同步。

## 方案
- 保留 #5246 的 issue 表最小载体卡片行实现（`pr_<num>_<scene>`，`issue.status` 单源）；
- `routes/issues.py`：`_pr_subscription_tickets` 列票据、`_session_pr_ticket` / `_require_pr_review_scope`
  做同 PR 归属鉴权、`_pr_ticket_not_found` 组装 404 降级体、`_set_pr_pseudo_pending_review` 扩展
  `body.pr_number` 一致性与 `resolved_as/ticket_id/pr_number/scene_id` 回执；
- 数字入口：`body.pr_number` 显式声明或 PR 订阅任务 `$PR_NUMBER` 命中自身时走 PR 维度；
- `event_pipeline.py`：`_inject_issue_pr_env` 对 `pr_<num>_<scene>` 注入 `GRAPE_PR_TICKET_ID`，
  不注入 `ISSUE_NUMBER`/`GRAPE_ISSUE_ID`；`executor.py` 白名单显式登记该键。

## 验收
见 Issue 评论 Spec 与 `docs/issue-6339/task.md`。`tests/test_issue_3593_pr_pending_review.py`、
`tests/runtime/test_issue_5246_pr_pseudo_pending_review.py`、`tests/test_issue_2695_pending_review_invalid_id.py` 全绿。