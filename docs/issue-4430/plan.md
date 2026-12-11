# Issue #4430 方案设计

## 1. 券的签发 / 校验单点
新增 `src/domains/mgmt/git_credential_grant.py`：

- `GIT_CREDENTIAL_PREFIX="gcred_"`、`GIT_CREDENTIAL_KIND="git_credential"`、
  `GIT_CREDENTIAL_TTL=600`。
- `issue_git_credential(...)`：随机 `gcred_` 明文 + sha256 落
  `session_api_tokens(kind=git_credential)`，`expires_at=now+ttl`；`session_key`
  用独立命名空间 `gitcredential:<原会话键>:<随机>`，避免与 tk_ 轮换/续期互相影响。
- `inspect_git_credential(token)`：按 sha256 + kind 查行，返回
  `missing/not_grant/unknown/expired/valid`；只读不消费（push 多请求需要复用同一券）。
- `verify_git_credential_for_repo(token, repo_key)`：追加仓库绑定校验。

## 2. 端点（`src/domains/mgmt/routes/repos.py`）
- summary/description 改写为如实描述两种模式。
- 新增查询参数 `one_shot: bool = False`。
- 默认返回增加 `auth_mode="direct_upstream"`、`one_shot=false`、
  `ttl_enforced=false`；`expires_in` 保留为刷新提示。
- `one_shot=true`：
  1. 受控判据仓（用户 API Key 通道）→ 400 `ONE_SHOT_NOT_APPLICABLE`；
  2. 无 `session_key` → 400 `ONE_SHOT_REQUIRES_SESSION`；
  3. 无 `GRAPE_GIT_PROXY_BASE` → 503 `GIT_PROXY_NOT_CONFIGURED`（不假装一次性）；
  4. 签发 `gcred_`，返回代理 `clone_url`（`proxy_clone_url`）、
     `auth_mode="git_proxy"`、`one_shot=true`、`ttl_enforced=true`；签发异常 →
     503 `GIT_CREDENTIAL_ISSUE_FAILED`，绝不退回长期 PAT。
- tko_ 分支补 `one_shot=false / ttl_enforced=true`（tko_ 自带 TTL，代理逐次校验）。

## 3. Git 代理鉴权（`src/api/git_proxy.py`）
- Basic password 以 `gcred_` 开头时走 grant 校验，不按 tk_/tko_ 解析。
- 先用 grant 行的 `repo_key` 解析 provider/owner/repo，再与请求路径比对仓库键；
  过期 → 401 `GIT_CREDENTIAL_EXPIRED`，跨仓 → 403 `GIT_CREDENTIAL_REPO_MISMATCH`，
  伪造/已清理 → 401 `GIT_CREDENTIAL_INVALID`；全部在调用上游前返回。
- 通过后把 grant 身份重建为 user dict（`auth_type=session_token`,
  `agent_type`/`user_id`/原 `session_key`），由既有 `_repo_token` 现解析上游 token；
  平台 token 不出现在客户端侧、也不落第二份明文。

## 4. 文档与契约
- 重新生成 `src/api/frontend/shell/openapi.json`（`scripts/regenerate_openapi.py`）。
- `_CREDENTIAL_TTL` 保持 600s（客户端刷新提示），`repo_bot_status` 注释同步措辞。
- `docs/issue-4430/{spec,plan,task}.md` 记录方案与降级依据（需求 Expected behavior 3）。

## 5. 测试（`tests/api/test_issue_4430_git_credential_one_shot.py`）
- 签发：同会话连续两次券值/sha 不同；过期；仓库绑定；未知前缀。
- 代理：有效券转发并注入上游 token（客户端券不进上游 Authorization）；
  过期券 401 且上游零调用；跨仓 403 且上游零调用。
- 端点：默认契约字段如实；`one_shot` 新券 + 代理地址 + TTL 字段；
  未配置代理 503；无会话身份 400。