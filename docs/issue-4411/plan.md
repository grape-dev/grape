# Issue #4411 方案设计

## 1. 变更面（按数据流自上而下）

```
上游 401 Bad credentials
   │
   ├─(A) 适配器错误层  src/domains/mgmt/vcs/base.py + github.py
   │      → RepoCredentialRejectedError(repo_key, provider, endpoint)
   │
   ├─(B) 错误码与文案  src/kernel/credential_errors.py
   │      → CREDENTIAL_TOKEN_REJECTED_UPSTREAM 文案含「仓库凭据」+ 仓库名 + 端点
   │      → credential_error_detail(..., repo_key=, endpoint=)
   │
   ├─(C) git-repo 透传层 src/api/git_repo_api.py::_vcs_req
   │      → 凭据来源分流（_IdentToken.source）：bot 仓库凭据 401
   │        ⇒ CREDENTIAL_TOKEN_REJECTED_UPSTREAM；user 本人凭据 401
   │        ⇒ TOKEN_PERMISSION_INSUFFICIENT（重新登录口径）；
   │        非 _IdentToken 的普通 str ⇒ 原契约不变
   │
   ├─(D) 提示文案单一来源  src/kernel/credential_errors.py
   │      → 仓库档文案只在 CREDENTIAL_ERROR_MESSAGES 定义一次
   │        （token_error 不另抄副本；401 判定与文案派生都在生产调用点）
   │
   ├─(E) 保存并验证     src/domains/mgmt/routes/settings.py
   │      → 401 / 通道异常分档稳定错误码；verified + verified_login 回执
   │      → 到期信息 data-only 落 rc（复用既有行，不迁移）
   │
   └─(F) 仓库维度健康状态
          src/domains/mgmt/user/credential_expiry.py → repo_credential_health()
          src/domains/mgmt/routes/settings.py GET → credential_health 字段
          src/api/frontend/app/src/views/SettingsView.vue → 状态 + 保存并验证回执
```

## 2. 关键实现

### (A) 适配器错误层

- `src/kernel/credential_errors.py` 新增异常 `RepoCredentialRejectedError`（继承
  `RuntimeError`，兼容既有 `except RuntimeError` 调用点；`str()` 保留
  `... failed (401): ...` 形态，`extract_http_status_from_exc` 判定不破）。
- 新增工厂 `as_repo_credential_error(exc, provider, repo_key="", endpoint="")`：
  只对 401 生效（其余异常原样返回 `None`，调用方 `raise ... if converted`）。
  端点优先取异常对象上的 `.url`，其次从消息里第一个 URL 提取，统一**剥掉 query**
  （`access_token` 可能在 query，绝不出现在文案里）。
- `base.py::_http_with_headers`：`HTTPError 401` → 抛上述错误，
  `endpoint = api_base + path`（无 query），`provider` 取自平台卡（无平台字面量分支）。
- `github.py`：仓库域委托（协作者 / webhook / 建仓 / 列表 / 权限查询）统一经
  `_repo_scoped()` 包装，401 转成带 `repo_key=github:owner/repo` 的仓库凭据错误，
  其它异常原样抛出（不改变既有布尔/异常契约）。

### (B) 错误码与文案

- `TOKEN_REJECTED_UPSTREAM` / `CREDENTIAL_TOKEN_REJECTED_UPSTREAM` 文案改为：
  「仓库凭据（Bot Token/PAT）已被上游平台拒绝（401，已失效或被吊销）：
   仓库 {owner}/{repo}，端点 {endpoint}；请在控制台仓库设置中更新并保存（保存即验证）」。
- `credential_error_detail(error_code, provider_name="", repo_key="", endpoint="")`
  增加后两个可选上下文参数（缺省空串 = 旧调用零改动），由 `RepoCredentialRejectedError.detail()`
  与 git-repo 透传层共用。

### (C) git-repo 透传层分流

`_vcs_req` 的 401 分支：
- `_ident_of(token)` 非空（`_IdentToken`，即 `_repo_token` 解析出的仓库凭据）
  → `error_code=CREDENTIAL_TOKEN_REJECTED_UPSTREAM`，`detail` 带
  `repo_key / provider / endpoint`，文案走 (B)；
- 空（普通字符串 token，历史契约断言面）→ 保持 `TOKEN_PERMISSION_INSUFFICIENT`。
- 403 分支语义完全不动（#4351 / #4992 契约）。

### (D) 文案单一来源 + 按凭据**来源**分流

- 仓库档文案只在 `src/kernel/credential_errors.py::CREDENTIAL_ERROR_MESSAGES` 定义
  一次，`credential_error_detail(..., repo_key=, endpoint=)` 只追加上下文后缀。
  `token_error.py` 不再提供同名副本（无生产调用点的双文案会让两处静默漂移）。
- 401 的判据是**凭据属于谁**，不是「token 有没有仓库归属」：`_repo_token` 的
  `USER_SCOPE` / 接管 / chat 分支返回的 `_IdentToken` 同样是用户本人凭据
  （`mod.user_token`），只按仓库归属判会把人身份 401 说成「仓库凭据失效」。
  因此 `_IdentToken` 增 `source`（`"bot"` / `"user"`），`_vcs_req` 按来源分流：
  bot → 仓库档（去仓库设置更新）；user → `user_token_invalid_msg`（重新登录）。
- 未标注来源的普通 `str`（会话/平台库路径）语义不变（#4351 / #4992 契约）。

### (E) 保存并验证

`update_gitcode_repo_config`：
- 探活（`verify_token` 或 `verify_token_with_headers`，与 #3386 同口径）失败时二分：
  - 401 → `401 CREDENTIAL_TOKEN_REJECTED_UPSTREAM`（detail 含 repo_key/provider/endpoint）；
  - 无状态码（provider 构造失败/网络）→ `502 TOKEN_VERIFY_UNAVAILABLE`；
  - 其余 4xx/5xx → 保留 `400 TOKEN_INVALID`。
  三种都发生在**写库之前**，保存结果不被吞。
- 成功回执补 `verified: true`、`verified_login`、`credential_health`；
- 成功后可取到期信息（`provider.token_expiry`，GitHub 无 → 跳过），
  data-only 写 rc `expires_at`（复用 `upsert_repo_credential_value`，不迁移）。

### (F) 仓库维度健康状态

- `credential_expiry.repo_credential_health(expires_at, marked_expired, has_credential)`
  —— 唯一判定处：`marked_expired` → `expired`；有到期时间 → `CredentialExpiry.parse()`；
  有凭据但平台无到期信息 → `none`；无凭据 → `none` + `has_credential=False`。
- `GET /settings/gitcode-repo/{owner}/{repo}` 新增 `credential_health` 字段
  （`state / expires_at / expires_in_days / has_credential`），保留既有
  `bot_token_status` 等键（前端与既有测试契约不动）。
- `SettingsView.vue`：仓库设置页展示健康状态徽章 + 「保存并验证」按钮，
  展示验证结果（登录名 / 稳定错误码文案），失败不清空输入、成功刷新健康状态。

## 3. 验证计划

| 验收 | 验证方式 |
|------|---------|
| 401 文案含仓库名 + 端点 | `tests/mgmt/test_issue_4411_repo_credential_diagnosability.py`（错误码表 + 异常 detail） |
| 仓库凭据 vs 用户凭据分流 | 同上：`_vcs_req` 带 `_IdentToken(source="bot")` → 仓库码；`source="user"` → 用户档 + 不提「仓库设置」；普通 str → 旧码；`_repo_token` USER_SCOPE 分支标 `source=user` |
| 保存并验证成功/失败 | 同上：`update_gitcode_repo_config` 桩 provider 四分支（成功落库 / 401 不落库 / 网络 502 不落库 / 其余 4xx → 400 TOKEN_INVALID 不落库） |
| 热更新免重启 | 同上：同进程改 rc 值后 `resolve_credential_detailed()` 立即返回新值（无重启、无缓存失效广播） |
| 健康状态语义 | 同上：ok/soon/expired/unknown/none + marked_expired |
| 无回归 | `tests/api/test_issue_4351_*`、`test_issue_4992_*`、`tests/mgmt/test_issue_3427_*`、`tests/kernel/test_token_error.py` + `make lint` + `check-arch.py` |

## 4. 风险与代价

| 风险 | 处置 |
|------|------|
| 401 错误码变更影响既有客户端 | 仅「仓库凭据 + 401」这一档改码；会话/平台库 401 与 403 契约冻结（既有用例锁定） |
| 文案变更影响既有断言 | 只改两条 401 文案；断言面向 `error_code` 的用例不受影响，文案断言逐个跑过 |
| 探活增加保存时延 | 已有实现同款（`verify_token`，一次 `GET /user`）；不新增额外往返（复用 `verify_token_with_headers`） |
| 到期信息落 rc 表 | data-only 键值（`expires_at`），无 DDL、无迁移；平台无到期信息则不写 |