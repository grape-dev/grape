# 6. 接企业统一身份（OIDC）

> 内网部署最常见的准入要求：不许用平台本地账号，必须走公司统一认证。
> 本文只讲**现在就能用**的 OIDC 接入；SAML 与 CAS 的当前状态在 6.4 说明，别按本文之外的想象去配。
> 登录渠道的总规则（`client_id` 落库位置、`server_base_url` 派生回调）见 [安装部署总览](./00-overview.md) 的「装好之后」一节。

## 6.1 先确认 IdP 是不是 OIDC

平台支持的三种渠道类型定义在 `configs/oauth-providers.json` 的 `_fields.type` 里：`oauth2 | oidc | saml`。三条线的实现状态不同：

| `type` | 能登进来 | 适合 |
|---|---|---|
| `oauth2` | 是 | 代码托管平台自带的 OAuth（GitCode / GitHub / Gitee / 华为云），已内置四张卡 |
| `oidc` | 是 | 标准 OpenID Connect IdP（Keycloak / Authentik / Okta / 企业自建） |
| `saml` | **否**，回调必然失败（见 6.4） | — |
| CAS | **未实现**（见 6.4） | — |

判断方法：IdP 的发现文档里如果有 `authorization_endpoint` / `token_endpoint` / `userinfo_endpoint` / `jwks_uri`，就是 OIDC；如果只有 `serviceValidate` 或 `p3/serviceValidate`，那是 CAS，暂不支持。

## 6.2 加一张 OIDC 渠道卡

`configs/oauth-providers.json` 是登录渠道的真源，**不需要复制模板**，直接在文件里加一张卡（顶层键就是渠道 id，会出现在回调路径 `/api/auth/callback/<渠道 id>` 里）：

```json
"corp-sso": {
  "name": "公司统一认证",
  "type": "oidc",
  "auth_url": "https://sso.corp.example/realms/grape/protocol/openid-connect/auth",
  "token_url": "https://sso.corp.example/realms/grape/protocol/openid-connect/token",
  "user_url": "https://sso.corp.example/realms/grape/protocol/openid-connect/userinfo",
  "scope": "openid profile email",
  "claims_map": {
    "id_field": "sub",
    "login_field": "preferred_username",
    "name_field": "name",
    "email_field": "email"
  },
  "brand_color": "#3168e0"
}
```

字段说明（前三个是必须的，缺任一张卡加载时就被拒）：

| 字段 | 必填 | 说明 |
|---|---|---|
| `auth_url` | 是 | 授权页地址，用户点击登录后跳这里 |
| `token_url` | 是 | 用 `code` 换 token 的端点 |
| `user_url` | 是 | 拉用户信息的端点（OIDC 一般就是 `userinfo`） |
| `scope` | 建议 | **必须含 `openid`**，否则拿不到 `id_token`，6.3 的兜底会失效 |
| `claims_map` | 否 | 覆盖默认字段映射，见下表 |
| `redirect_uri` | 否 | 留空 = 由 `server_base_url` 派生为 `https://<域名>/api/auth/callback/corp-sso` |
| `brand_color` | 否 | 登录页按钮的品牌色 |
| `pkce_enabled` | 否 | 该 IdP 支持 PKCE 时可开 |

`claims_map` 的默认值（不写就用这套，定义在 `src/kernel/auth_sdk/channel_strategy.py` 的 `OidcChannelStrategy._DEFAULT_CLAIMS`）：

| 键 | 默认取 claim | 用途 |
|---|---|---|
| `id_field` | `sub` | 账号绑定的主键 |
| `login_field` | `preferred_username` | 平台登录名 |
| `name_field` | `name` | 显示名 |
| `email_field` | `email` | 邮箱 |

> `claims_map` 目前**不在** `oauth-providers.json` 的 `_fields` 说明表里（那张表只列到 `accept_header` 一类 OAuth2 字段），但代码确实读它。以本文为准。

`client_id` / `client_secret` **不要写进这个文件**：唯一落点是数据库 meta，在管理面「登录渠道」里填。文件里出现会被加载器剥离并告警。

改完 `configs/oauth-providers.json` 后**重启 `grape-server`** 才生效（`configs/` 是 bind mount）：

```bash
cd deploy && docker compose --env-file ../.env restart grape-server
```

## 6.3 两个会把人卡住的校验

### `id_field` 不能是邮箱

身份归一化里有一条硬校验：绑定主键不允许看起来像邮箱。

```python
# src/kernel/auth_sdk/channel_strategy.py（normalize_identity_claims）
if "@" in external_id:
    raise ChannelAuthError(
        f"external_id value {external_id!r} looks like an email address — "
        f"binding key must be a stable persistent identifier, not an email (S46)")
```

所以 `claims_map.id_field` 只能是 `sub`、工号、`employeeID` 这类**持久标识**。把 `id_field` 设成 `email` 会让所有用户登录失败，且报错在回调阶段、看起来像 IdP 的问题。

### userinfo 拿不到字段时会回落解 `id_token`

```python
# channel_strategy.py（OidcChannelStrategy.handle_callback）
user = _oauth.get_user_info(provider, access_token) or {}
if not user:
    id_token = str(tokens.get("id_token") or "")
    if id_token and id_token.count(".") == 2:
        ...  # base64 解 payload，取 sub / preferred_username / name / email
```

这条兜底要求 token 响应里真的带 `id_token`——也就是 `scope` 里必须有 `openid`。如果 IdP 只发 `access_token`，且 `user_url` 又拉不到字段，登录会以"identity claim missing external_id"结束。排查顺序：先看 `scope`，再看 `user_url` 是否指对了 userinfo 端点。

## 6.4 SAML 与 CAS 现在别配

**SAML（`type: saml`）**：卡片能配、`validate_card()` 会通过、点击能跳到 IdP，但**回调必然失败**。原因是断言校验函数没有任何注入点——唯一的实例化点是 `channel_strategy.py` 文件底部 `register_channel_strategy("saml", SamlChannelStrategy())`，没传 `verify_assertion`，而 `handle_callback()` 在该依赖为空时直接抛 `saml assertion verification not configured`。用户会在 IdP 认证成功之后才看到 `saml_verify_failed`，很难自行归因。

**CAS（`type: cas`）**：不存在。全仓库没有 CAS ticket 校验、没有 `serviceValidate` 调用。

两者都在推进中，跟踪对应的 issue，不要在正式环境配置它们——界面上会出现一个谁都登不进来的入口。

## 6.5 配完自检

| 检查项 | 怎么做 | 期望 |
|---|---|---|
| 卡片被加载 | 重启后打开登录页 | 出现「公司统一认证」按钮；没出现说明卡片被拒（看 `grape-server` 启动日志里的加载告警） |
| 回调地址对得上 | IdP 侧登记的 `redirect_uri` 与平台派生值逐字节比对 | `https://<域名>/api/auth/callback/corp-sso`，`localhost` 与 `127.0.0.1` 不可混用 |
| 能换来 token | 点登录 → IdP 认证 → 看 `grape-server` 日志 | 无 `invalid_client` / `redirect_uri_mismatch` / `identity claim missing external_id` |
| 账号绑定正确 | 登录后看账号页的绑定信息 | 登录名是 `preferred_username` 而不是一串编号（编号说明 `login_field` 取空了，回落到了 `external_id`） |
