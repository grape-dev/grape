# Spec: Issue #8140 — GitCode 托管凭据选择与 401 回退

## Objective
修复同账号 PAT 失效（上游 401）+ OAuth 有效时，GitCode 托管仍选中失效 PAT、丢失回退元数据、失败被误归因为全局 bot 的问题。

## Scope
- `get_user_token_for()` 的 PAT 回退判定从 403 扩展到 401/403，均只重试同账号 OAuth 一次。
- 托管链路 `resolve_owner_token()` 透传 `UserToken` 的 `credential_kind`/`pat_fallback`/`provider` 元数据。
- 401 回退后按凭据维度回写 PAT `health=expired` + 可读原因，不批量投影托管仓 `host_status`。
- 失败归因与 502 文案区分 user token / repo bot / global bot，并记录 OAuth 回退结果。
- 探针与托管同源：GitCode `verify_token()` 走共享 `_req` 回退，探针标注实际使用凭据。

## Out of Scope
- 不反转 PAT 优先解析顺序。
- 不改 GitHub/Gitee/GitLab 用户令牌语义。
- 不自动删除凭据；不做页面补绑入口。

## Acceptance Criteria
- PAT 401 + OAuth 200：`add_collaborator`/`find_existing_webhook` 经 `_req()` 自动重试一次成功。
- PAT 401 + OAuth 401：只重试一次，不刷新风暴，返回明确用户凭据失效错误。
- `resolve_owner_token()` 保留 `credential_kind`/`pat_fallback` 元数据；#7347 403 用例全绿。
- 回退成功后 PAT 凭据维度 `health=expired`，托管仓 `host_status` 不被误改。
- 探针与托管一致，结果/日志体现实际凭据（pat/oauth/oauth_fallback）。
- 双失效托管失败文案不再误报“全局 bot 不可用”。