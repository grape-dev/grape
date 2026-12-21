# Plan: Issue #4766

## 根因
#6339 reland #3593 之后，PR-only 派发侧把审核点载体从 `GRAPE_ISSUE_ID` 迁到
`GRAPE_PR_TICKET_ID` + `PR_NUMBER`，但 #6197 写入 QA runbook 的 `$GRAPE_ISSUE_ID`
指引没有同步。运行手册与运行时 env 契约分叉，照着执行必得空 `--issue_id`。

## 改动面
| 文件 | 改动 |
|------|------|
| `grape-architecture-guardian-v3` / `grape-architecture-guardian` 的 `SKILL.md` | 主入口置点载体按 `$GRAPE_PR_TICKET_ID` 分派：PR-only 用 `$PR_NUMBER`，真实 Issue 用卡片 id；置点响应 `issue_id` 续接 |
| `architecture-guardian-3-runbook.md` / `architecture-review-runbook.md` | Step 6b / Step 4b 同口径分派，头部 env 清单补 `$GRAPE_PR_TICKET_ID` |
| `.grape/skills/qa/code-quality/qa-cli/references/qa-runbook.md` | 置点按 `$GRAPE_PR_TICKET_ID` 分派（PR-only `$PR_NUMBER` / 真实 Issue `$ISSUE_ID`）；置点响应 `issue_id` 续接 |
| `.grape/skills/qa/code-quality/qa-cli/SKILL.md` | env 表补 `GRAPE_PR_TICKET_ID`，标注 `GRAPE_ISSUE_ID` 在 PR-only 不注入 |
| qa-cli `grape-cli-reference.md`、`grape-skill-validator/references/validator-runbook.md` | 补 PR-only 置点/续接分支 |
| `tests/runtime/test_issue_4766_pr_sub_runbook_contract.py` | 三份 runbook + 两个技能主入口的置点载体守卫 |

## 不在范围
- 不改 pending-review 业务逻辑（#5246/#3593/#6197 已实现）。
- 不改 PR 订阅去重/过滤；不改前端。

## 决策
运行时以 `GRAPE_PR_TICKET_ID` 独立承载 PR 标识，不把伪 id 塞回 `GRAPE_ISSUE_ID`
（后者语义是 issue 表主键，#528 口径）。因此修复落在文档对齐，而非改运行时。