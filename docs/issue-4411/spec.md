# Issue #4411 规格（实现承接版）：仓库凭据失效后的自助更新与可诊断错误

> 上游权威规格：Issue #4411 评论「[Issue Agent] 📋 Spec Document v2」。
> 本文是实现承接（coding 节点）版本，只把 v2 的四条验收落到具体代码落点、语义裁定
> 与验证口径上；需求与验收内容不改动。
> 目标分支：`arch-weekly-11-yaw`。

## 问题（现场）

GitHub 仓库接入凭据（PAT）失效后：

1. 所有 `grape git-repo` 读写统一返回 `401 Bad credentials`（上游原文），
   `error_code` 仍是 `TOKEN_PERMISSION_INSUFFICIENT`，文案不指向「仓库凭据」，
   也没有仓库名与端点——排障方向被带到「会话 token」上；
2. 控制台仓库设置页保存 bot token 失败时只回 `400 TOKEN_INVALID`（通用文案），
   401/网络两类原因被折叠，保存结果与验证结果混在一起；
3. 更新凭据后是否需要重启才能恢复，取决于凭据解析是否请求级现算；
4. 仓库维度看不到凭据健康状态（只有一句 `bot_token_status == expired` 时的红字）。

## 目标语义（本实现口径）

1. **401 分类**：上游 401 一律携带 `repo_key / provider / endpoint`；
   凭据类型为「仓库凭据」时错误码 `CREDENTIAL_TOKEN_REJECTED_UPSTREAM`，
   文案指向「仓库凭据」并含仓库名与端点，**不得**提示重新注入会话 token。
   平台库（会话 token）路径的 401 语义保持不变（`TOKEN_PERMISSION_INSUFFICIENT`，
   #4351 契约不回归）。
2. **保存并验证**：`PUT /api/settings/gitcode-repo/{owner}/{repo}` 保存即调
   `GET /user` 轻量探活；成功回 `verified=true` 与 `verified_login`，
   失败回稳定错误码（401 → `CREDENTIAL_TOKEN_REJECTED_UPSTREAM`，
   通道异常 → `TOKEN_VERIFY_UNAVAILABLE`），且**保存结果不被吞**（失败即未写入）。
3. **免重启**：凭据解析保持请求级现算（无进程级快照缓存）；同一进程内更新后，
   下一次 git-repo 读写即命中新凭据——由回归用例锁定。
4. **仓库维度健康状态**：复用 `CredentialExpiry` 的
   `ok / soon / expired / unknown / none` 语义投影到仓库维度，不新增表、不做迁移。

## 已阅读的既有实现（落点确认）

| 关注点 | 落点 | 现状 |
|--------|------|------|
| 上游 401 抛出处（适配器） | `src/domains/mgmt/vcs/base.py::GenericVcsProvider._http_with_headers` | 裸 `RuntimeError("... failed (401): ...")`，无仓库/端点上下文 |
| GitHub 仓库域操作 | `src/domains/mgmt/vcs/github.py`（委托 `kernel.ports.repos`） | 401 透传 `UpstreamAPIError`，无仓库上下文 |
| git-repo 透传层 401 | `src/api/git_repo_api.py::_vcs_req` | 401 → `TOKEN_PERMISSION_INSUFFICIENT` + 上游原文，未区分凭据类型 |
| 401 文案常量 | `src/kernel/credential_errors.py::CREDENTIAL_ERROR_MESSAGES` | 两条 401 文案都未含仓库名/端点 |
| 401 文案分流 | `src/domains/runtime/vcs/token_error.py` | 有 `platform_display_name` / 用户与 bot 两档，缺「仓库凭据」档 |
| 保存并验证端点 | `src/domains/mgmt/routes/settings.py::update_gitcode_repo_config` | 已 `verify_token`，但异常一律折叠成 `400 TOKEN_INVALID` |
| 显式绑定端点（参照实现） | `src/domains/mgmt/routes/repos.py::bind_repo_bot_token` | 401 → `TOKEN_REJECTED_UPSTREAM`；本实现与之对齐口径 |
| 凭据解析 | `src/domains/mgmt/auth/credential_resolver.py` | 每次调用读库，进程内无快照缓存 |
| 到期语义 | `src/domains/mgmt/user/credential_expiry.py` | `CredentialExpiry.parse()` → `ok/soon/expired/unknown/none` |
| 控制台仓库设置页 | `src/api/frontend/app/src/views/SettingsView.vue` | 保存无验证回执、无健康状态 |

## 语义裁定（避免与既有契约漂移）

1. **401 是否改错误码，按「凭据类型」判定，不按平台判定**：
   `_vcs_req` 的 token 是 `_IdentToken`（`_repo_token` 的解析产物，携带 `ident`）
   → 仓库凭据路径，401 归 `CREDENTIAL_TOKEN_REJECTED_UPSTREAM`；
   普通 `str` token（无仓库归属）→ 保留 `TOKEN_PERMISSION_INSUFFICIENT`
   （`tests/api/test_issue_4351_*`、`test_issue_4992_*` 的既有断言不回归）。
2. **不改存储形态**：仓库凭据到期时间复用既有 rc 表数据行
   （`upsert_repo_credential_value(repo_key, "expires_at", ...)`，与 #4301
   `workflows_write` 同款 data-only 写法），不新增表、不新增列、不迁移。
   平台不提供到期信息（GitHub PAT）→ 健康状态为 `none`，不猜测、不伪造 `ok`。
3. **保存即验证失败不落库**：验证发生在写库之前（与 `bind_repo_bot_token` 同序），
   失败返回稳定错误码并保留「未保存」语义，避免用户以为已保存。
4. **敏感值只脱敏回显**：健康状态/验证回执只回 `login`、到期状态与错误码，
   不回 token、不回上游报文原文。
5. **接入类判定：否**——不改 `src/domains/mgmt/auth/providers.py` 与
   `configs/oauth-providers.json`，不扩白名单、不改 OAuth 绑定流程。
   平台名一律经 `platform_display_name()` 派生，不新增平台字面量分支。

## 验收（对应 Spec v2）

- [ ] 401 文案指向「仓库凭据」且含仓库名与端点（`git-repo` 透传层 + 适配器 + 错误码表）
- [ ] 控制台可编辑仓库凭据并触发即时验证（保存并验证闭环，成功/失败都回执）
- [ ] 更新凭据后无需重启即恢复 git-repo 读写（请求级现算，用例锁定）
- [ ] 控制台仓库维度展示凭据健康状态（`ok/soon/expired/...`）
- [ ] 现有测试全通过
- [ ] 新增用例覆盖：401 分类（仓库凭据 vs 会话 token）、保存并验证（成功/失败）、热更新免重启