# Spec: Issue #4766 — PR 订阅场景缺 GRAPE_ISSUE_ID 导致 pending-review 审核点无法置入

## 问题
PR 订阅事件（`issue_id` 形如 `#pr_<pr_num>_<uuid>`）没有真实 Issue 卡片行。原反馈
（反馈 ID 8689，任务 t_509df8d0996b，技能 `grape-architecture-guardian-v3`）中，
qa 技能的 `flow_nodes=pending-review` 需要 `grape issues pending-review --issue_id <值>`：
用任务的 `issue_number` 调用返回 404，用 `#pr_` 形态被 CLI 参数校验拒绝，Medium 级
发现项只能人工处理。

服务端能力已由既有 Issue 收敛：
- #5246：`POST /api/issues/{issue_id}/pending-review` 接受 PR 订阅伪 id；
- #5468：PR 订阅派发解析真实关联 Issue 并注入数字 `ISSUE_NUMBER`/`GRAPE_ISSUE_ID`；
- #6339（reland #3593）：PR-only 场景改注入 `GRAPE_PR_TICKET_ID`，`$PR_NUMBER` 可作
  纯数字 `--issue_id`，由会话任务归属解析为 PR 票据；`GRAPE_ISSUE_ID`/`ISSUE_NUMBER`
  在该场景不再注入。

## 剩余缺口
QA 运行手册仍把 PR-only 场景的 `--issue_id` 写成 `$GRAPE_ISSUE_ID`，声称它是伪 id。
该变量在 PR-only 场景为空，照抄会得到 400 `invalid issue_id`，审核点仍无法置入。
qa-cli runbook 完全没有 PR-only 分支。

## 目标
- QA 运行手册（guardian v2/v3、qa-cli）在 PR-only 场景改用真实注入的载体：
  `$PR_NUMBER`（CLI 0.3.4 纯数字）或 `$GRAPE_PR_TICKET_ID`（伪 id，非 CLI）。
- 明确 `$GRAPE_ISSUE_ID` 在 PR-only 场景不注入，禁止传空值。
- 保留无法承载时的 404/400 降级路径：PR 评论承载审核结论。

## 范围记录
- runbook 正文：`qa-cli/references/qa-runbook.md`、
  `grape-architecture-guardian/references/architecture-review-runbook.md`、
  `grape-architecture-guardian-v3/references/architecture-guardian-3-runbook.md`。
- 契约与入口说明同步：两份 guardian `SKILL.md`、`validator-runbook.md`、
  两处 `grape-cli-reference.md`（均为变量口径与入口指引，非改审核流程）。

## 验收
- 上述 runbook / 入口说明的 PR-only 审核点指引引用上述变量，不再把 `$GRAPE_ISSUE_ID` 当伪 id。
- 置点后的 `review-pass`/`review-reject` 必须带 `--issue_id`；`PLACED_ISSUE_ID` 仅作同轮快捷值，
  下一轮任务按 `$GRAPE_PR_TICKET_ID` 是否存在重新解析：PR-only 取
  `grape issues status get --issue_id "$GRAPE_PR_TICKET_ID"` 的 `id`，真实 Issue 取
  `$GRAPE_ISSUE_ID` 或 `grape issues detail` 的 `issue_id/.id`。
- 回归测试覆盖 runbook 文案守卫（置点载体与续接 id 解析），环境契约由既有
  #3593/#6197 测试承载；现有相关测试保持绿。