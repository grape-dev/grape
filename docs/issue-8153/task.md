# Issue #8153 — 任务拆解（Task）

| # | 任务 | 状态 | 验证 |
|---|------|------|------|
| 1 | `session_token_by_sha` 带出 `revoked_at` | 完成 | `tests/runtime/test_issue_8153_token_renew_terminal.py` |
| 2 | `inspect_session_token` 暴露 `revoked` / `revoked_at` | 完成 | 同上 |
| 3 | `renew_task_token` 拦截终态任务与已撤销令牌 | 完成 | 同上 |
| 4 | `sync_task_session_token` 拦截终态任务 | 完成 | 同上 |
| 5 | `classify_session_token_failure` 消费 `revoked` 标记（过期后归为撤销） | 完成 | `tests/runtime/test_issue_8153_token_renew_terminal.py` |
