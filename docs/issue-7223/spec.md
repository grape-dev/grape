# Issue #7223 Spec — qa 审查不通过分支只登记审核点（不决策）

## Objective
为 qa 等审查参与方提供只登记 `review_points`/`references`、不做 review 决策的入口，使审查不通过分支的 Critical/Required 质疑可留证、可读回、可触达；节点归属与 review 决策语义不变。

## Scope
- 新增只登记端点：非当前待审核节点 owner 的审查参与方（qa/sre/issue/coding）可写审核点快照，不改 stage/status/owner。
- `pending-review` 越权返回结构化 403（`error_code=review_owner_mismatch`，附 owner 与建议动作），在写任何 issue 字段前拒绝。
- 登记成功与 403 拒绝均落 `review_point` 事件，并向 Issue 归属人发飞书通知（含 Issue/PR 号、质疑摘要、登记人 agent_type）。
- 契约与帮助文本同步：`issues review-points` 子命令进入 OpenAPI。

## Out
- 不改 `review-pass`/`review-reject` 的节点 owner 决策权限。
- 不改 qa 审查判据口径与控制台页面。

## Acceptance Criteria
- [x] qa 对审查阶段 Issue 调用只登记端点成功，`issues detail.review_point.references` 读回质疑摘要。
- [x] 登记不改变 stage/status/owner；`review-pass`/`review-reject` 仍仅节点 owner，qa 调用返回结构化 403 且无部分写入。
- [x] 登记成功与 403 均写 events 并触发飞书通知。
- [x] `pending-review` 帮助文本与实现一致，`issues review-points` 出现在契约。
- [x] 新增 qa/coding/sre/issue × review-points / pending-review 权限矩阵用例。
