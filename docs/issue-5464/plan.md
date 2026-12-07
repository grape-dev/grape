# Plan — Issue #5464 实现方案

## 设计主线
解绑必须删远端资源 → 重托管必须识别并清理残留 → 错误按原因分层。

## 改动点
1. `src/domains/mgmt/user/db.py`
   - `remove_managed_repo`：**先**存在性预检（未登记返回 None、零副作用）→ **先**同行事务清理该仓库 `grape_t_repo_credentials` 的 `bot` / `webhook` 行（失败抛 `RepoCredentialCleanupError`、托管行保留，可重试）→ **再**删除 `managed_repos` 行。顺序不可颠倒（复审 CS3-08）。
2. `src/domains/mgmt/routes/repos.py`
   - `remove_managed_repo` 路由：远端 webhook 删除改为多令牌候选（owner / repo bot / global bot / 解析令牌），**已验证的 owner 令牌**返回 404 视为幂等成功（hook 已不存在）；非 owner 候选的 404 视为「无权限兜底文案」继续试下一候选；**全部候选**均为 401/403 → **403 `PERMISSION_DENIED`（retryable=false，给出换凭据指引）**，其余 → 502 并保留托管行。bot 协作者清理失败不阻断（重托管幂等邀请/复用）。
   - `host_repo`：新增 `_existing_webhook_decision(stored_secret, owner_mode)`（两参数、两象限）——owner 模式（路径 B 或 github_web 方言）有密钥则复用校准，否则先删后建；非 owner 模式遇残留密钥重建。
   - `host_repo` 命中 `source=rc`：用 `vcs_user_permission_status` 探机器人真实权限（三态）。明确 401/403/404 或 200 但低于 maintainer → 清失效 rc、换掉失效 bot 令牌、回落邀请流程；网络/5xx/限流 → `unknown`，保守沿用。
   - 解绑成功与失败分支均落审计事件 `repos_unmanage`（detail 带 repo_key / webhook_id / credentials / result），并在 `auth/audit.py` 白名单登记，避免被静默丢弃（复审 C3）。
   - 新增 `_host_failure_exception`：权限/凭据类失败 → 403 + 可操作指引 + `retryable=false`；网络/5xx → 502 结构化可重试。GitHub/通用两条兜底路径统一走它。
3. `src/domains/mgmt/user/repo_manager.py`
   - 新增 `get_member_permission_status` / `get_github_collaborator_permission_status` / `vcs_user_permission_status`：确定性 403/404 不再吞成 `None`/`""`，保留状态码供上层区分「确认无权限」与「没探到」；旧函数保持原契约（委派实现）。
4. `src/domains/insight/public/__init__.py`
   - 新增 `delete_repo_credentials(repo_key, cred_types)`：多行同事务删除，避免 bot/webhook 两次独立提交留下半清状态。
5. `src/domains/mgmt/routes/_vcs_error_map.py`
   - 新增 `host_permission_detail` 与权限类重试提示，杜绝「托管服务暂时不可用（权限不足…），请稍后重试」混合文案。

## 测试
- `tests/mgmt/test_issue_5464_rehost_after_unbind.py`
  - 解绑清空 bot/webhook 凭据；解绑后 `repo_has_bot_credential=false`（重托管不再命中残留 rc）。
  - 残留 webhook 复用/重建决策（owner_mode 两象限 × 有无密钥两态）。
  - 权限 403 / 暂时性 502 分层与文案断言。

## 风险
- 解绑因 webhook 删除失败而返回 502、保留记录：符合「不分叉」目标，用户可修复权限后重试或使用修复托管。
- 凭据清理进 insight 域：通过 `src.domains.insight.public` 原语执行，不跨域写表。
