# Issue #7704 需求文档：pulls merge 消费 allow_cross_issue 与会话 token 受控通道

## 背景
PR 原生关联 Issue 与当前任务 Issue 不一致时，`pulls merge` 的 409 提示要求显式传
`allow_cross_issue=true`，但合并端点未声明/透传该参数，仍返回相同 409；同时
`pulls update` 对该字段返回 `session_token_scope_denied`，`pulls issues unlink` 被
治理门 403，形成合并死锁。

## 目标
- `pulls merge` 消费 `allow_cross_issue`，按同仓会话/角色与目标 Issue 存在性放行并落审计、回显审计字段。
- 为会话 token 提供受控 unlink 通道：仅本任务 PR 的无关 Issue 关联可解绑并落审计。
- 校验失败错误体携带可操作字段：参数名、所需角色、`next_step`。

## 范围
- In：`PRMergeBody.allow_cross_issue`、`_release_guard_reject` 合并跨单分支授权/审计/回显、
  `pulls issues unlink` 会话受控通道、403/409 可操作字段。
- Out：不改 PR 原生关联创建规则、QA/冲突门禁语义、普通合并权限模型；`pulls update`
  的字段级拒绝口径保持不变（会话通道仍不携带 `allow_cross_issue`）。

## 验收
- 跨 Issue 关联 PR 传 `allow_cross_issue:true` 且同仓会话/角色满足 → 合并放行并回显
  `cross_issue_override`/`cross_issue_targets`/`cross_issue_audit`；
- 目标 Issue 不存在或探测失败 → fail-closed 409；
- 跨仓会话无权限 → 403 且错误体含参数名、所需角色与 `next_step`；
- 会话 token 可对同一任务 PR 执行 `pulls issues unlink`（落跨单审计），非本任务 PR 403；
- 现有相关测试通过，新增测试覆盖放行/拒绝/审计回显/会话 unlink 通道。
