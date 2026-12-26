# Plan: Issue #8140

1. 扩展 PAT 回退判据（`repo_manager.pat_403_fallback_token` / `retry_pat_scope_403`）支持 401 与 403，401 跳过 403 scope 签名门槛，仍限单次同账号 OAuth 重试。
2. `get_user_token_for()` 产出的 `UserToken` 增加 `provider`，`_IdentToken` 同步拷贝；`_host_identity.resolve_owner_token()` 保留令牌对象元数据而非静默 `.strip()` 成 `str`。
3. `retry_pat_scope_403()` 在 PAT 401 时调用凭据维度 `record_credential_failure()` 标记 `health=expired` 与可读原因；`with_oauth_token` 在 PAT 回退已失败时跳过重复刷新。
4. `repos.py` 的 `add_collaborator` / query webhook / create webhook 401 按实际凭据主体（user_token/repo_bot/global_bot）生成失败状态与 502 detail，并附 `oauth_fallback` 结果；仅真实全局 bot 失效写“全局 bot 不可用”。
5. `GitCodeProvider.verify_token()` 改用共享 `_req()`；`_probe_vcs_maintainer` 透传令牌对象并标注 `credential_used`（pat/oauth/oauth_fallback）。
6. 测试覆盖：401 回退成功与双失效、健康维度回写不投影 host_status、元数据保留、collaborator/webhook 回退、502 归因、探针同源；回归 #7347 403 回退与既有 host 用例。