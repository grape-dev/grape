# Spec: Issue #6197 — PR 订阅场景伪 issue_id 置 pending-review 审核点

## 问题
PR 订阅派发任务（PR 无关联 Issue）的 `GRAPE_ISSUE_ID` 形如 `#pr_<pr_num>_<scene_id>`，
原反馈（反馈 id 15346，任务 t_eeb449185a3d，事件 114049 / issue 2338，QA 技能
`grape-architecture-guardian-v3`）中 `grape issues pending-review --issue_id` 对该伪 id
返回无说明 404，Medium 级发现项被迫降级为 PR 评论，审核点机制失效。

Issue #5246 已在服务端落地伪 id → 审核点载体卡片映射。本 Issue 收口该场景的残余缺口：

- 伪 id 分支缺少与数字链路同口径的鉴权（非 devops agent 可绕过白名单置位）；
- 无法映射（无对应 PR 订阅事件）时只有 404 message，未给出可执行替代入口；
- QA 运行手册仍按 Issue #528 把「PR 无关联 Issue」降级为跳过 Issue 命令 / 仅发 PR 评论，
  与已支持的伪 id 置位能力分叉；
- `docs/openapi` 源设计文档仍写「只能纯数字」，与 `help/api` 用户面契约不一致。

## 目标
- 伪 id `#pr_<pr_num>_<uuid>` 经 HTTP `POST /api/issues/{issue_id}/pending-review`
  正常落库（`status=pending_review`、`review_status=pending_review`），重复幂等；
- 无订阅事件时返回结构化 404（`reason=pr_subscription_not_found` + `hint` 替代入口）；
- 畸形伪 id / 空 id 仍 400 `invalid issue_id`；数字内部 id 行为不变；
- 伪 id 分支与数字链路同口径鉴权（devops agent 白名单 + `review:decide` scope）；
- `help/api`、`docs/openapi` 与 QA runbook 同步该场景能力与限制。

## 验收
- 新增 `tests/runtime/test_issue_6197_pr_subscription_pending_review.py` 覆盖：
  伪 id（uuid scene）置位 / 幂等 / 读回、结构化 404 + hint、非法 id、数字 id 回归、
  非 devops agent 403、runbook 文档守卫。
- `tests/runtime/test_issue_5246_pr_pseudo_pending_review.py`、
  `tests/test_issue_2695_pending_review_invalid_id.py` 保持绿。