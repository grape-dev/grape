# Task: Issue #6648

- [x] `_repo_token` 代执行只认机器人身份，禁止跨身份回退（`identity="bot"`）
- [x] 回帖身份链取不到即失败关闭，不回落执行链 `mod.bot_token(rk)`（路径 B 归属者 PAT）
- [x] 抽出统一凭据耗尽结构化失败 `_repo_credential_unavailable_exc`
- [x] `_delegated_write_token` 收敛取凭据 + 守卫的重复调用
- [x] `update_issue` labels/assignee 写回绑定机器人凭据
- [x] `create_issue` assignee 写回绑定机器人凭据
- [x] `_guard_delegated_write_identity` 身份守卫 + 审计
- [x] 回归用例：连续多次/缓存过期/凭据轮换、执行链不回落、两条写回路径、守卫拒绝
- [x] 回归用例接入 CI（`.github/workflows/lint.yml`）