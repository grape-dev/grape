# Task: Issue #6778

- [x] M1 凭据 fail-fast + CredentialUnavailable 归因
- [x] M2 phase=delivery + DeliveryFailed 归因
- [x] M3 worktree.bundle 幂等 repush + 路由
- [x] M4 dirty/untracked 归档 WARN 与事件记录
- [x] 回归测试（`tests/runtime/test_issue_6778_credential_delivery_repush.py`）
- [x] M5 契约重定基 + public 操作登记 + CI 门禁登记
- [x] 自审查与 PR