# GitCode 个人托管仓 Agent 身份排障 Runbook（Issue #8312）

## 根因
- 平台卡把 `provider == "gitcode"` 直接写进 `webhook_path_b`，webhook 验签位被当作身份开关。
- 托管流程对 path B 仓库写 `managed_repos.host_user_id`，凭据解析链（`TokenResolver` /
  `credential_resolver`）按 `host_user_id` 跳过仓库 bot 与全局 bot，最终使用 owner OAuth。
- 托管/修复流程在 path B 下跳过了邀请接受与 Maintainer 权限复核，bot 未真正成为成员。

## 复现
1. 以个人账号托管 GitCode 个人仓（`host_user_id` 非空）。
2. 触发 VOD/coding 在 Issue/PR 发评论。
3. 评论作者显示为仓库所有者账号，而不是 `grape_bot`。

## 修复
- 平台卡拆分独立能力位：`webhook_secret_mode`（random_secret/token_compare，仅 webhook 验签）与
  `agent_credential_mode`（bot_required/owner_allowed，Agent 身份链）。
- 四个平台统一契约：仓库级 bot 优先，否则已配置的全局 bot；`agent_identity=bot`。
  机器人未入仓/权限不足时必须邀请/接受邀请并复核 Maintainer(access_level>=40)，
  补不上则显式阻断 `bot_permission_required` 并写审计，禁止回退个人 token。
- 仅未配置全局 bot 时允许个人凭据，并显式标记 `credential_level=user`、
  `agent_identity=owner` 与审计。
- 托管、repair 与存量补齐使用仓库托管人个人 token 仅用于邀请 bot 并授予 Maintainer，
  复核 >=40 后落仓库级 bot 凭据并切回 bot；托管人 token 缺失/失效/邀请失败列入阻断清单。
- 评论/PR 回帖在全局 bot 配置时禁止回退 caller/owner token，缺失 bot 身份记录
  `bot_identity_missing` 并阻断；A2A skipped_nodes 与 review_anchor 同口径。

## 门禁
- 平台卡能力位跨表读链路校验（`webhook_secret_mode` / `agent_credential_mode` 列贯通）。
- TokenResolver / credential_resolver bot-first 单测与 owner fallback 断言。
- 托管邀请接受不得再受 `_use_path_b` 门控。
- #5374 随机密钥回归、#5993 provider 中立门禁回归保持通过。

## 排障检查项
1. 查仓库 `managed_repos.agent_identity`：`bot` / `owner`（未配置全局 bot）/ `blocked`（补齐失败）。
2. 查审计 `bot_permission_required` / `path_b_blocked` / `repo_agent_identity_fallback` 的
   `repo_key`、`credential_level`、`agent_identity` 字段。
3. 用全局 bot token 调 `collaborators/{bot}/permission` 复核管理档
   （GitHub maintain/admin；GitCode/Gitee/GitLab Maintainer，`access_level >= 40`）。
4. 确认平台卡 `agent_credential_mode=bot_required`，GitCode/GitLab 为
   `webhook_secret_mode=random_secret`。
5. 复核 `grape_t_repo_credentials` 存在该仓 `cred_type='bot'` 行。
6. 权限门槛区分：Agent 写门槛（评论/建 PR/推送/执行写回）GitHub 接受
   push/maintain/admin，GitLab/Gitee/GitCode 接受 write/Developer 及以上；管理门槛
   （托管/repair/存量邀请/webhook 管理）按第 3 项 Maintainer 复核。`validate` 返回
   `usable=true` 仅表示写可用，跳过邀请前必须另行通过管理档复核。
7. 管理面入口：`GET /api/repos/agent-identity/inventory?provider=<p>` 盘点存量仓，
   `POST /api/repos/agent-identity/repair`（`{"provider": "<p>", "dry_run": true|false}`）
   批量补齐；`GET /api/repos/agent-identity/blocked` 查看阻断清单（按当前用户/组织过滤，
   支持 `offset`/`limit` 分页）。
