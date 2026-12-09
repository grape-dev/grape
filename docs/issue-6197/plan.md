# Plan: Issue #6197

## 改动点
| 模块 | 改动 |
|---|---|
| `src/domains/runtime/routes/issues.py` | `_set_pr_pseudo_pending_review` 增加 devops agent 白名单 + `REVIEW_ACTION` scope 鉴权（与 `_session_devops_issue` 同口径）；无订阅事件 404 改为结构化错误（`reason` + `hint` 指向 PR 评论替代入口） |
| `.grape/skills/qa/ai-coding-review/grape-architecture-guardian-v3/` | SKILL 与 runbook：PR 无关联 Issue 场景 Medium 级仍用 `$GRAPE_ISSUE_ID` 伪 id 置 pending-review；服务端不支持时替代入口为 PR 评论 |
| `.grape/skills/qa/ai-coding-review/grape-architecture-guardian/` | runbook：同口径更新（Issue #528 降级只覆盖 A2A，不覆盖审核点） |
| `help/api/11-issues.md` / `docs/openapi/11-issues.md` | 同步 Issue #5246 伪 id 契约；补充无法唯一映射的 404 + 替代入口；两文件恢复字节一致 |
| `tests/runtime/test_issue_6197_pr_subscription_pending_review.py` | 新回归：HTTP 伪 id 置位、幂等、读回、结构化 404、非法/数字 id、鉴权、文档守卫 |

## 关键决策
- 核心映射复用 #5246 的 `ensure_pr_subscription_card` + `_set_issue_pending_review_with_prior`，
  不新增状态源、不改 schema；
- 伪 id 分支补鉴权而非新增端点，避免与数字链路权限分叉；
- 无法映射时保持 404 但补 `hint`（Spec 方案 2），调用方可自助改用 PR 评论；
- 运行手册保留 A2A 降级（`issue_number` 必须为数字），只解除审核点降级。

## 风险
- 数字链路回归 → 不改数字分支，补回归用例；
- runbook 语义过度放宽 → 明确仅 pending-review 例外，A2A 仍不发起；
- 文档分叉 → `docs/openapi/11-issues.md` 与 `help/api/11-issues.md` 复制后 `cmp` 校验一致。