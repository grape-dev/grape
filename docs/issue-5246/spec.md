# Spec: Issue #5246 — pending-review 支持 PR 订阅伪 id

## 问题
PR 订阅任务（PR 无关联 Issue）的 `GRAPE_ISSUE_ID` 形如 `#pr_<pr_num>_<scene_id>`。
`POST /api/issues/{issue_id}/pending-review` 入口强制纯数字，PR-only 场景 Step 6b
结构性不可执行：审核点无法登记，QA 审核闭环缺失。

## 目标
- PR 订阅伪 id 调用 pending-review 返回 2xx、`changed=true`；
- 置位后 `issues detail.review_point` / `pipeline.review_status` / `issues status get`
  均读回 `pending_review`；
- 数字 issue_id 既有链路（幂等短路、prior_status/status 回执、通知）不回归；
- 非法 id（空段、`abc`、畸形 `#pr_`）仍明确 4xx。

## 方案
- 入口校验放宽为「纯数字内部 id 或合法 `#pr_<pr_num>_<scene_id>`」，畸形仍 400；
- PR 伪 id 在 `issue` 表建/复用**最小审核点载体行**（`issue_number=pr_<pr_num>[_<scene>]`，
  `stage=synthetic/pr` 标记隔离），复用 `issue.status`/`review_points`/`review_refs` 单源；
- 仓库作用域 = 会话 token 绑定仓库，并校验该仓库存在对应 PR 订阅事件；
- PR-only 场景不写任务会话、不发飞书审核通知（避免误发无关真实 Issue）；
- 列表排除载体行、PR 伪卡片读回 `review_point`/`review_status`；detail/status 按伪 id 读回。

## 验收
见 Issue 评论 Spec 与 `docs/issue-5246/task.md`。