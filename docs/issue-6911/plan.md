# Plan: Issue #6911

## 上下文解析
`release_guard.resolve_session_write_context` 一次读取 `agent_tasks` 单行，汇总全部来源：
任务 Issue 绑定（`_task_issue_from_raw`，复用 `resolve_session_task_issue` 的编号口径）、
PR 订阅伪键绑定的 PR 号、`env_extra` 的 `ISSUE_NUMBER`/`PR_NUMBER`
（`decrypt_env_extra_with_status`，report 策略不自愈）、同会话 PR 写事件（台账按
`(provider, repo_key, origin_task, PR 号)`）。`recognized`/`unrecognized` 由同一份
字段命中表派生。chat 会话同口径排除。

## 归属判定
`git_repo_api._agent_pull_foreign_denial` 以 Issue 锚点（任务 Issue 或注入 Issue）比对
PR 显式关联；台账 `origin_task`、同会话写事件按 `(provider, repo_key, PR 号)` 采信。任务
PR 绑定与注入 `PR_NUMBER` 不带仓身份，仅在目标仓就是会话仓时采信，跨仓同号不放行。无
Issue 锚点的关联仓 PR 返回 `pr_ownership_no_task_context`（带字段清单）；有锚点但上游详情
不可用返回 `pr_ownership_unverifiable`。

## 台账
建 PR 记 `pr`（`origin_task` = 建 PR 的任务）；改 PR 与正常 PR 评论另记 `pr_write`
（`issue_number` = PR 号，`origin_task` = 写方任务），与 Issue 号段的 `issue_comment`
分离。守卫查询原语 `outbound_ledger_session_touched_pr` 只匹配 PR 号段。
