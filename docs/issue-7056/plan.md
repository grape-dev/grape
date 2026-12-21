# Plan: Issue #7056 — 通道降级可诊断化

## 方案概述
在「通道不可用」分支把隐式降级改为显式契约：响应携带 `error_code` / `degraded` /
`comment_target` / `degraded_actions`，行为由显式开关控制；分支守卫输出独立结果标记。
默认沿用既有自动回退以保持对外行为兼容；写错对象的防护由调用方显式传 `allow_merged_fallback=false` 收紧。

## 改动点
| 模块 | 改动 |
|------|------|
| `src/api/git_repo_api.py` | `CommentBody` 新增 `allow_merged_fallback`（默认 true）；`create_pull_comment` 405 默认回退到关联 Issue 并置 `degraded=true` / `degraded_reason=pr_merged_405`，显式 `allow_merged_fallback=false` 才返回 422 `pr_comment_channel_closed`（含关联 Issue 号） |
| `src/domains/runtime/routes/issues.py` | 新增 `_review_forbidden`；`_session_devops_issue` / `_set_pr_pseudo_pending_review` / `_require_pr_review_scope` / `issue_pending_review` 的 403 补 `error_code` + `next_step` |
| `src/domains/runtime/routes/webhook.py` | `_A2A_DEGRADED_ACTIONS`；`_a2a_skip_response` 对 `pr_subscription_a2a_disabled` 输出 `degraded_actions` |
| `src/domains/runtime/engine/branch_guard.py` | `_guard_outcome_ctx` + 结果标记：fail-open 路径 `guard=fail-open (skipped) reason=...`，真实校验 `guard=passed` |
| `.grape/skills/qa/openspec-pr-reviewer/references/openspec-review-runbook.md` | Step 4 与错误表登记 405 / 已合入 MR 评论通道关闭与开关 |
| `help/api/10-git-repos.md`、`docs/openapi/10-git-repos.md` | PR 评论 create 契约同步新开关与降级字段 |

## 关键决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 405 回退默认行为 | 默认回退 + 显式 fail-closed 开关 | 保持既有对外行为兼容；需要写错对象防护的调用方显式传 false |
| 降级表达 | 结构化 `error_code` / `degraded` / `next_step` | Agent 需可编程判断与替代动作 |
| pending-review 权限口径 | 只补诊断，不改能力矩阵 | qa 403 根因是 owner/scope 判定，改矩阵会扩大权限面 |
| 分支守卫输出 | fail-open 与 passed 独立标记 | 两者都 exit 0，无标记不可辨 |

## 测试
- `tests/runtime/test_issue_754_pr_comment_fallback.py`：默认回退 + 显式 fail-closed。
- `tests/api/test_issue_6584_verdict_comment.py`：开关回退的 degraded/comment_target。
- `tests/runtime/test_issue_pending_review.py`：403 的 error_code / next_step / owner。
- `tests/runtime/test_issue_2555_a2a_skip_reason.py`：degraded_actions。
- `tests/runtime/test_issue_7056_branch_guard_result_marker.py`：fail-open 与 passed 标记。