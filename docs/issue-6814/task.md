# Task: Issue #6814

- [x] 子项 1：调用方 `(repo_key, operation)` 永久 4xx 退避 1h + 200 清退避（`issue_poll_breaker` / `event_pipeline._vcs_get_issue`）
- [x] 子项 2：`note_caller_error` 聚合指标 + 一次性归属人提示（保持窗口去重、不写仓库级台账）
- [x] 子项 3：`_repo_token` 凭据类型 403 稳定 `error_code` + 组合判别表（HTTP 仍 403）
- [x] 测试：退避/恢复/429/指标基数/一次性提示/403 分型
- [ ] pending：子项 4 第三方 Go 客户端归属待运维确认，不纳入本轮验收