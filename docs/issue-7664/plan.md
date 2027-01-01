# Plan: Issue #7664

## 归属判定
`src/api/git_repo_api.py` 的 `_agent_pull_foreign_denial` 保留既有权威信号（任务 PR 绑定、
同会话写事件、台账 `origin_task`、PR 显式关联 Issue、会话仓 head 兜底）。新增承载 PR 复用
分支：目标 PR 的结构化关联 Issue（`issues` / `inner_issue_nums`）含当前任务 Issue，且 head
分支解析出的 Issue 号与当前任务 Issue 一致时放行；任一不一致仍拒绝。

## 拒绝文案
非本任务 PR 的 403 保留 `error_code=session_token_scope_denied`，`reason` 改为
`pulls_update_foreign_pr`，文案明确「非本任务 PR / 任务归属校验拒绝，不是 token 权限不足」，
与上游 `TOKEN_PERMISSION_INSUFFICIENT` 区分。

## 测试
新增 `tests/api/test_issue_7664_pulls_update_redispatch_reuse.py`：同 Issue 同 head 放行、
跨 Issue 拒绝、同 Issue head 不一致拒绝、拒绝文案原因区分。