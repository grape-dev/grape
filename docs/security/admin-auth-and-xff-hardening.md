# 管理端认证加固设计方案

- 范围：管理端 JWT 签名密钥与用户 JWT 分离、`require_admin` 查库校验（§1）；**用户 JWT 轮换池的严格校验/fail-closed**（§1.4）；reset-password 管理员密码二次确认（step-up，§2）。
- 关联：`docs/security/credential-key-separation.md`（凭据信封密钥与 `JWT_SECRET` 分离、011 迁移与派生读开关）、`docs/security/key-rotation.md`（三域自动轮换、shared leader/两阶段、热加载）。
- 说明：本分支覆盖上述两项管理端加固；其它安全风险另行跟踪，不在本方案范围内。本方案是纵深防御与后续 MFA 的落点，不能替代对其它风险项的修复，也不能替代对已泄露凭据的轮换。

## 0. 背景与威胁模型

| 场景 | 攻击步骤 | 既有问题 |
|---|---|---|
| 管理端 token 伪造 | 用泄露的 `JWT_SECRET` 本地签 `role=admin` JWT → `/api/admin/*` 全部放行 | 管理端 token 与用户 token 共用签名密钥；`require_admin` 仅比较 `token_version`（小整数，可猜） |
| 管理端 token 被窃后的密码重置 | 拿到 admin token 后 `POST /api/admin/users/{id}/reset-password` 改任意账号密码 → 真实登录接管 | reset-password 只校验 admin JWT，无旧密码/MFA/二次确认 |

**X-Forwarded-For（本次不修改部署模板）**：应用侧已有可信代理判定（`TRUSTED_PROXY_IPS` 命中时采信 `X-Forwarded-For` 首段，否则使用 socket 对端地址）；管理端登录与 reset-password 的审计/限流 IP 经 `get_client_ip(request)` 解析，遵循该判定。本分支不修改 nginx 部署模板；XFF 的覆盖式部署要求与发布次序见 `deploy/README.md`，线上由运维侧保证 LB/WAF 覆盖 XFF、应用端口只暴露给 nginx。相关部署整改另行跟踪。

## 1. 管理端 JWT 与用户 JWT 密钥分离 + 查库

### 1.1 目标

- `JWT_SECRET` 泄露后**不能**伪造管理端 token（攻击者拿到的不再是可用凭据）。
- 管理端身份判定以数据库为准（账号存在性 + `token_version`），不再只信 JWT 声明。
- 不改变普通用户 token / API Key / 会话 token 的行为。

### 1.2 方案

**(a) 管理端专用签名密钥：config 轮换池优先 + env 兼容回退**（`src/kernel/auth_sdk/jwt_utils.py`）

管理端密钥与用户面 `JWT_SECRET` 拆开，并与用户面 `jwt` 一样支持 `security.json` config 轮换池：

```
_admin_signing_key():
  1. configs/security.json admin_jwt.secret_keys + kid_current（轮换池，kid:secret,...）
     → 用 kid_current 的 secret 签发，payload 带 kid
  2. env ADMIN_JWT_SECRET（兼容回退，单密钥、无 kid）→ 签发不带 kid
  3. 生产判据命中且 1/2 都未配置 → raise RuntimeError（fail-closed）
  4. 开发/测试且 1/2 都未配置 → sha256("grape-admin-jwt:" + 当前普通签发密钥)（域分离，不带 kid）

_admin_verify_secret(kid):
  - 有 kid：只在 admin_jwt.secret_keys 中按 kid 查；未知 kid、池未配置/非法、secret 缺失或 <32 → 拒绝，
    不回退 env（否则移除旧 kid 后旧 token 仍可验）
  - 无 kid（env-only 中间版本签发的 token / 旧 token）：env ADMIN_JWT_SECRET（≥32 生效）；
    生产判据下无 env → 拒绝；仅开发/测试回退开发域分离哈希
```

- 配置格式：`admin_jwt.secret_keys = "k1:<secret1>,k2:<secret2>"`，`admin_jwt.kid_current = "k1"`。
  每个 secret ≥32 字符，不得等于 `JWT_SECRET` 或 `jwt.secret_keys` 任一 secret；`secret_keys` 非空时
  `kid_current` 必须在池内。池已配置但非法（格式错、重复 kid、`kid_current` 缺失或不在池、密钥过短）→
  直接报错，**不静默回退 env**。
- 签发：`create_access_token` / `create_refresh_token` 在 `role == "admin"` 时使用管理端密钥；命中轮换池时
  payload 带 `kid`（当前签发 kid），env 回退 / 开发回退不带 kid。**不再使用用户面 `jwt.secret_keys` 池**；
  开发/测试回退为普通签发密钥的域分离哈希。
- 验签：`verify_access_token` / `verify_refresh_token` 先**不验签**读取 `role`；`role == "admin"` 时**只用**
  管理端密钥验签（规则见上），不回落 `JWT_SECRET` / `jwt.secret_keys` 池。用 `JWT_SECRET` 或
  `jwt.secret_keys` 签的 admin token 一律 401。
- 轮换：新 kid 加入 `admin_jwt.secret_keys` → `kid_current` 切到新 kid → 旧 kid 保留到旧 token 过期 →
  移除旧 kid；带已移除 kid 的 token 一律 401。access 15 分钟；refresh 滚动 7 天（绝对上限 30 天）。
  可手动（CLI `--rotate admin_jwt`）或开启 `key_rotation.domains.admin_jwt` 自动轮换（默认关闭；仅已配
  config 池的域；宽限默认 `grace_days=30` 覆盖 refresh；自动轮换需显式声明 `key_rotation.mode`：
  单机 `single_host`、多实例 `shared` 且所有签发/验签方共享同一份 `security.json`；`enabled=true` 但
  mode 未声明/非法时自动不执行；见 `docs/security/key-rotation.md`）。
- **首次上线直接配池即可**：`ADMIN_JWT_SECRET` 是本分支才引入的（含中间 env-only 版本）；本分支之前管理端
  token 用用户 JWT 密钥签名。首次升级本分支后，旧 admin token 因验签密钥分离**必然全部失效**（管理员重登），
  因此首次上线只需在 `configs/security.json` 配 `admin_jwt.secret_keys` + `kid_current`，
  **不需要**设置/保留 `ADMIN_JWT_SECRET`。
- 无 kid env token 兼容路径仅用于**已部署过 env-only 中间版本**的环境（或测试/开发）：这类环境升级到轮换池
  时旧 token 无 `kid`；短暂保留 `ADMIN_JWT_SECRET` 可继续验旧 access/refresh，旧 refresh 被使用时换发带
  kid 的新 token（滚动 7 天、绝对上限 30 天）；旧 token 过期或撤掉 env 后需重登。
- 轮换影响：无池时换 `ADMIN_JWT_SECRET` 仍使全部管理端 token 失效；池轮换只淘汰被移除 kid 的 token；
  换 `credential_keys` 不影响管理端 token。
- 启动门禁（`security_config.admin_jwt_startup_error()`）：`secret_keys` 非空时校验格式、`kid_current`
  在池内、每个 secret ≥32 且不复用 `JWT_SECRET` / `jwt.secret_keys`；env `ADMIN_JWT_SECRET` **即使池已配置**，
  只要设置了也做 ≥32 / 不复用校验；池与 env 都未配置时才在生产判据下报错要求显式配置（首选轮换池；
  首次上线直接用池时可省略 env）。
- **运行时材料校验（Round9 补齐）**：生产判据下签发、验签与热加载复用 `admin_jwt_config_error` 同一
  实现——池内每个 secret 不得等于 `JWT_SECRET` 或 `jwt.secret_keys` 任一 secret；env `ADMIN_JWT_SECRET`
  不得弱/复用；生产判据且池/env 都未配置时不得签发，无 kid 旧 token 验签也不回退 dev。热改池为复用
  材料（如 `a1:<JWT_SECRET>`）后：下一次签发抛错；旧/伪造 admin token 验签拒绝（不返回 dev/复用密钥）。
  开发态（非生产判据）无池/env 时保留 dev 域分离兼容；池/env 已配置时的材料独立性在开发态同样校验。
  解析/校验结果按原始输入（池原文、`kid_current`、`ADMIN_JWT_SECRET`、`JWT_SECRET`、`jwt` 池原文、
  生产判据）缓存，任一变化即重算（热加载/热改池不会命中旧校验）。- 配置生效：`admin_jwt` 池 / `kid_current` / `key_rotation` 策略属 `security.json` 热加载范围，变更约 1s
  内自动生效（无需重启，见 `docs/security/key-rotation.md` §6）；`JWT_SECRET` / `ADMIN_JWT_SECRET` 等 env
  变更仍需重启；启动门禁只在启动时执行（热改 `env=production` 不会重跑，确认配置后应重启复验）。
  `security.json` 读取失败/坏 JSON 时保留 last-known-good（不清空、不降级）；业务性错误（如复用材料、
  短 key）仍按上述运行路径 fail-closed。

**(b) `require_admin` 查库收紧**（`src/api/deps.py` + `src/domains/mgmt/admin/db.py`）

新增 `get_admin_auth_state(admin_id)`，一次查库返回 `{token_version, username, is_super}`：

| 情况 | 响应 |
|---|---|
| JWT 无效/过期 | 401 `SESSION_EXPIRED` |
| `role != admin` | 403 `Admin only` |
| 查库异常 | 503 `ADMIN_AUTH_UNAVAILABLE`（fail-closed，不放行） |
| 账号不存在 | 401 `USER_NOT_FOUND` |
| `ver` 与库内 token_version 不一致 | 401 `SESSION_REVOKED` |
| 通过 | 返回 admin 身份；`username` 以库为准 |

- 原有受限口令 scope（`pwd_change`；未知非空值同样按受限处理）逻辑保留且仍在版本校验之后。
- 用户侧身份解析（如 `/api/auth/me`）不认 admin token（既有行为）；`get_current_user_or_api_key_or_admin`
  命中的 admin token 同样走 `require_admin` 查库校验。
- `/api/admin/refresh` 同样走 `get_admin_auth_state` 校验存在性与 `token_version`：查库异常
  503 `ADMIN_AUTH_UNAVAILABLE`、账号不存在 401 `USER_NOT_FOUND`、版本不符 401 `SESSION_EXPIRED`
  （与 `require_admin` 的 `SESSION_REVOKED` 区分以兼容既有刷新语义）；新 token 的 `username`/`ver` 取库值。

### 1.3 不变量 / 兼容

- 正常用户 access/refresh token 语义、API Key、`tk_`/`tko_` 不变；但若配置了 `jwt` 轮换池，池配置非法
  时用户 token 签发与 mgmt 启动改为 **fail-closed**（见 §1.4），不再回退 `JWT_SECRET`/随机密钥。
- 管理端升级：本分支之前 admin token 用用户 JWT 密钥签名，升级后旧 token 必然全部失效、管理员需重登；
  首次上线直接配 `admin_jwt` 池即可，无需 env。仅**已部署过 env-only 中间版本**的环境存在无 kid 的
  env 签名 token：保留 `ADMIN_JWT_SECRET` 期间它们仍可验，旧 refresh 使用后换发带 kid 的新 token；env
  撤掉或旧 token 过期后需重登。
- 生产判据命中且 `admin_jwt` 轮换池与 `ADMIN_JWT_SECRET` **都未配置**时，管理员登录/刷新签发报错
  （fail-closed），不会回退 `JWT_SECRET` 或 `credential_keys`；已设置的 env 过短或复用 JWT 密钥同样被
  拒绝（启动门禁与签发/验签路径）。
- `admin_jwt` 池 / `key_rotation` 策略变更约 1s 内热生效；env 变更、`credential_keys` 变更与启动门禁需重启
  （见 `docs/security/key-rotation.md` §6；`credential_keys` 另需 011 类重封）。

### 1.4 用户 JWT 轮换池的严格校验（fail-closed，与 `admin_jwt` 同口径）

`security.json` 的 `jwt.secret_keys` + `jwt.kid_current` 与 `admin_jwt` 采用同一校验口径；**只当这两个
字段有任一非空时按池校验**（两者都空 = 无池）。**无池时的行为取决于生产判据**：
`is_production()`（`security.json env=production`）**或** DB/主机 prod 标记
（`dev_envelope_forbidden_reasons()`：`GRAPE_HOST_ENV`、prod DSN/库名/主机）命中 → 无池禁止签发、
`validate_jwt_secret()` False（强 `JWT_SECRET` 也不放行）；非生产无池才保留 `JWT_SECRET`/开发随机回退。

* 配置示例：`"jwt": { "secret_keys": "k1:<secret1>,k2:<secret2>", "kid_current": "k1" }`；
  每个 secret ≥32 字符，`kid_current` 必须在池内，`secret_keys` 非空时 `kid_current` 不得缺失；
  只写 `kid_current` 而 `secret_keys` 为空同样非法。
* 非法情形（池语法错、`kid_current` 缺失或不在池、任一 secret <32、只有 `kid_current` 无池）→ 记录
  明确错误（如 `jwt.kid_current 不在 jwt.secret_keys 中`、`jwt.secret_keys[kid] 过短`）；
  `validate_jwt_secret()` 返回 `False`；`_get_signing_secret()` / `create_access_token` /
  `create_refresh_token` **抛 `RuntimeError`，绝不回退 `JWT_SECRET` 或开发随机密钥**（即使
  `JWT_SECRET` 很强）。
* 启动门禁：`main.py` / `grape_server.py` 的 `_startup_security_check()` 把 `user_pool_config_error()`
  作为显式错误（`JWT 密钥池配置错误：...`）；**任何环境（含开发/测试）**命中池配置错误都拒绝启动；
  生产判据下无池（即使强 `JWT_SECRET`）同样拒绝启动/签发。
* 验签边界：池内 kid 的 secret ≥32 才可验签，**<32 的 kid 即使被 `kid_current` 命中或出现在 token 的
  `kid` 中，验签也直接拒绝**；≥32 的旧 kid 在池内仍可验旧 token（不误伤在线会话）；`kid_current`
  写错/缺失但池语法合法时旧 kid 仍可验；**池语法错误**时池不可解析，所有带 `kid` token 验签失败。
  无 `kid` 旧 token 仍按 env 强 `JWT_SECRET` 回退（非生产无强 env 时用开发随机兜底；生产判据下无强
  env 则拒绝），但生产判据下**不能据此签发**。
* 热加载与 last-known-good：运行中把**业务配置**改坏（如 `kid_current` 写错、短 secret）→ 下一次签发
  fail-closed、`validate_jwt_secret()` False；改回合法恢复（旧 kid 验签按上条保留）。若 `security.json`
  读取/解析失败、缺失、顶层非对象或已知字段类型错误 → 保留上次成功配置（last-known-good），不清空、
  不降级生产判据；文件恢复后自动重读。**首次启动无 last-good** 时缺失按空配置、坏 JSON 返回空并重试，
  生产判据需同时用 `GRAPE_HOST_ENV`/DB prod 标记兜底（见 `docs/security/key-rotation.md` §6）。启动门禁
  只在启动时执行，热改坏配置不会触发启动门禁退出，但运行路径按上条 fail-closed；确认修复后建议重启复验。
* 测试：`tests/kernel/test_user_jwt_pool_validation.py` 覆盖非法池 fail-closed、**生产判据（含 DB/主机
  prod 标记）无池禁止签发**、短 secret kid 验签拒绝/≥32 旧 kid 可验、无池非生产回退不变、热加载
  好→坏→好、`main.py`/`grape_server.py` 启动门禁在 dev 与 production 下均报池错误/生产无池拒绝；
  `tests/kernel/test_security_hot_reload.py` 覆盖 last-known-good（坏 JSON/删除/字段类型错误保留旧配置）。

## 2. reset-password 管理员密码二次确认（step-up）

### 2.1 目标

仅凭一个 admin token（被窃/伪造）不能重置任意用户密码；无 MFA 体系下的等价强度：要求管理员当前密码。

### 2.2 方案

- 接口契约变更：`POST /api/admin/users/{user_id}/reset-password` 请求体
  `{ "password": str, "admin_password": str }`，其中 `admin_password` 为管理员自己的当前密码。
- 校验顺序（先鉴权、再二次确认、后业务校验）：
  1. 请求体缺 `admin_password` → 422（Pydantic 必填，路由不执行、不写审计）。
  2. `admin_password` 为空/全空白 → 403 `ADMIN_REAUTH_REQUIRED`，写审计 `admin_password_reset_reauth_failed`
     （reason=`missing_admin_password`）。
  3. `verify_admin_password_by_id(admin.id, admin_password)`（bcrypt/旧 sha256 兼容）失败 → 403
     `ADMIN_REAUTH_FAILED`，写审计（reason=`bad_admin_password`）；校验异常按失败处理（fail-closed）。
  4. 通过后才进入密码长度/强度校验（400 `PASSWORD_TOO_SHORT` / `WEAK_PASSWORD`）→ 目标用户存在性（404）
     → 改密并 `token_version + 1`。
- 新增 `admin_db.verify_admin_password_by_id`（按 `admin_accounts.id` 取 hash，`verify_password` 校验，
  异常 fail-closed 返回 False）。
- 失败审计：`admin_password_reset_reauth_failed` 已登记在 `EVENT_TYPES`，经 `log_audit` 写入 `audit_logs`；
  记录 `operator_id`、`user_id`、`ip` 与 `detail={"reason": ...}`，不落管理员密码。
- 限流：二次确认尝试接入 `login_throttle`（账号维度 `admin-reauth:<admin_id>`，并叠加 IP 维度，IP 取
  `get_client_ip(request)`）；达到阈值后返回 429（响应含 `code`/`message`/`retry_after`），限流拒绝同样写审计
  （reason=`rate_limited`）。
- 管理台：`AdminView.vue` 重置密码弹窗增加 “Admin password (confirm)” 输入框；成功/取消/遮罩关闭弹窗均清空
  该字段；文案走 i18n；前端仅用 `trim()` 判空，提交时保留原值（与后端原值校验一致，避免含首尾空格的密码误判）。
- 契约要点：缺字段 422；空白串 403 `ADMIN_REAUTH_REQUIRED`；错误密码 403 `ADMIN_REAUTH_FAILED`；限流 429。
- 说明：系统目前**没有已实现的 TOTP/MFA**（只有设计文档），因此本方案是密码 step-up；后续上 MFA 时把管理员密码
  校验替换为 TOTP 二次验证即可，接口形状不变。

### 2.3 兼容

- 旧版管理台前端不带 `admin_password` → 422（Pydantic 必填），需与后端同步发布前端；旧浏览器缓存继续加载旧
  `admin-view.js` 时同样表现为 422。
- 直接传空白 `admin_password` → 403 `ADMIN_REAUTH_REQUIRED`（并写审计）。
- 脚本/自动化调用方需补 `admin_password`。
- 测试：管理台管理员账号需有已知口令（测试 fixture 已准备），供 step-up 用例校验。

## 3. 测试场景

| # | 场景 | 期望 |
|---|---|---|
| 1 | 用 `JWT_SECRET` 伪造 `role=admin` access token | 401（admin 专用密钥验签失败） |
| 2 | 用 `JWT_SECRET` 伪造 `role=admin` refresh token | 401（同上） |
| 3 | 正常 admin 签发/验证/刷新 | 通过 |
| 4 | 管理员账号被删 / token_version 变化 | 401（查库 fail-closed） |
| 5 | 查库异常 | 503 `ADMIN_AUTH_UNAVAILABLE` |
| 6 | reset-password 缺 `admin_password` 字段 | 422（Pydantic 必填；路由不执行、不写审计） |
| 7 | reset-password 传空白 `admin_password` | 403 `ADMIN_REAUTH_REQUIRED`，写审计（reason=`missing_admin_password`） |
| 8 | reset-password 带错管理员密码 | 403 `ADMIN_REAUTH_FAILED`，写审计（reason=`bad_admin_password`） |
| 9 | 二次确认失败达到限流阈值后再次调用 | 429，写审计（reason=`rate_limited`） |
| 10 | reset-password 带正确管理员密码 | 200，目标 `token_version` +1，写审计 `admin_password_reset` |
| 11 | 配置 `admin_jwt` 轮换池签发 | 新 token payload 带 `kid`（当前 kid）并可验签；池优先于 env（测试：`test_admin_token_signed_with_config_pool_carries_kid`、`test_config_pool_takes_priority_over_env_admin_secret`） |
| 12 | 轮换：旧 kid 保留 / 移除 | 旧 kid 在池内时旧 token 有效，移除后旧 token 401；新 token 带新 kid（测试：`test_admin_key_rotation_keeps_old_kid_then_revokes`） |
| 13 | 带 `kid` 的 admin token 用未知 kid / env 密钥伪造 | 401：已知 kid 只查池；未知 kid 不回退 env（测试：`test_admin_token_with_invalid_kid_rejected`） |
| 14 | env-only 中间版本/旧的无 kid token | env 保留时可验；生产判据下无 env 拒绝；撤 env 后失效；首次上线直接配池无需 env（测试：`test_legacy_env_token_without_kid_still_verifies_during_migration`、`test_legacy_no_kid_token_rejected_in_production_without_env`） |
| 15 | `admin_jwt` 配置非法（格式、缺 `kid_current`、短密钥、复用 JWT 密钥） | 签发与启动门禁报错，不静默回退 env（测试：`test_admin_signing_key_rejects_invalid_config_pool` 与 `tests/api/test_security_review_fixes.py` 的 `test_admin_jwt_startup_error_*`） |
| 16 | `admin_jwt` 池热更新 / 自动轮换 | 配置变更约 1s 内热生效（无需重启）；轮换后旧 kid 保留时旧 token 可验、移除后 401；自动轮换按 `key_rotation.domains.admin_jwt`（默认关；需显式 `mode`；首轮只写基线；宽限 `grace_days` 默认 30 天；多实例 shared 走 leader+两阶段；见 `docs/security/key-rotation.md`）（测试：`tests/kernel/test_security_hot_reload.py`、`tests/kernel/test_security_key_rotation.py`、`tests/api/test_security_rotation_wiring.py`） |
| 17 | 用户 JWT 池配置非法（`kid_current` 拼错/缺失、池语法错、短 secret、只有 `kid_current` 无池） | `validate_jwt_secret()` False；签发抛 `RuntimeError` 不回退 env/随机；`user_pool_config_error()` 给出明确原因；mgmt 启动门禁在 dev 与 production 都拒绝启动并输出「JWT 密钥池配置错误：...」；池内 **<32 的 kid 验签直接拒绝**（即使 kid_current 命中）；≥32 旧 kid 仍可验；池语法错时带 kid token 不可验；无 `kid` 旧 token 保留强 env `JWT_SECRET` 回退（生产下不能据此签发）（测试：`tests/kernel/test_user_jwt_pool_validation.py` 的 `test_invalid_pool_config_fails_closed`、`test_short_other_key_invalidates_signing_but_keeps_old_kid_verify`、`test_old_kid_tokens_still_verify_when_kid_current_broken`、`test_startup_gate_reports_user_pool_error`） |
| 18 | 用户 JWT 池热加载（好→坏→好）/ 无池回退 / 生产判据 | 运行中改坏后下一次签发 fail-closed、旧 kid 可验；改回合法恢复新 kid 签发；`(secret_keys, kid_current)` 均空时：非生产保留强 `JWT_SECRET`/开发随机回退；**生产判据（`is_production()` 或 DB/主机 prod 标记）且无池 → `validate_jwt_secret()` False、签发抛 `RuntimeError`（强 env 也不放行）、生产启动门禁要求池**；无强 env 时生产下无 kid 旧 token 也不再用随机兜底（测试：`test_hot_reload_good_bad_good`、`test_no_pool_strong_env_fallback`、`test_no_pool_dev_random_fallback`、`test_production_criteria_without_pool_fails_closed`、`test_production_criteria_no_pool_no_env_no_ephemeral_verify`、`test_startup_gate_requires_user_pool_under_production_criteria`） |
| 19 | 管理端运行时材料校验 / 热改复用材料 | 生产判据下签发+验签+热加载复用 `admin_jwt_config_error`：热改池为 `a1:<JWT_SECRET>` 后签发抛错、旧/伪造 admin token 验签拒绝（不回退 dev/复用密钥）；env `ADMIN_JWT_SECRET` 复用 `JWT_SECRET`/`jwt.secret_keys` 或过短同样拒绝；缓存按原始输入失效；开发态无池无 env 的 dev 域分离兼容保留（测试：`test_admin_runtime_hot_reload_rejects_pool_reusing_jwt_secret`、`test_admin_runtime_rejects_env_reusing_jwt_secret`、`test_admin_runtime_rejects_admin_pool_reusing_jwt_pool`、`test_admin_runtime_material_validation_cached_and_invalidated`） |

## 4. 实施清单

| 文件 | 改动 |
|---|---|
| `src/kernel/auth_sdk/jwt_utils.py` | `_admin_signing_key` / `_admin_verify_secret`：`admin_jwt` 轮换池 > env > 开发域分离；admin 签发带 `kid`，验签按 `kid` 只查池 / 无 `kid` 回退 env 或开发密钥；**运行时签发/验签复用 `admin_jwt_config_error` 材料校验**（生产判据下池/env 复用 `JWT_SECRET`/`jwt.secret_keys`、env 过短、生产无池无 env 均拒绝；缓存按原始输入键控）；**用户 `jwt` 池 `_evaluate_user_pool` 严格校验**（kid_current 命中、每个 secret ≥32、只有 kid_current 无池也报错），非法时 `validate_jwt_secret()` False、签发抛 `RuntimeError` 不回退 env/随机；**生产判据（`is_production()` 或 DB/主机 prod 标记）且无池 → 禁止签发（强 env 也不放行）**；池内短 secret kid 验签拒绝、≥32 旧 kid 保留、无 `kid` 旧 token 保留 env 回退；`user_pool_config_error()` 暴露原因 |
| `src/kernel/security_config.py` | 新增 `admin_jwt` / `llm_broker` 池读取（`get_admin_jwt_*` / `get_llm_broker_*`）、`parse_secret_pool`、`secret_material_error`、`credential_key_material_error_for`；`admin_jwt_startup_error()` / `admin_jwt_config_error()` 启动与运行时共用；`security.json` 热加载（约 1s TTL + 文件指纹 + **last-known-good**：读取/解析失败、缺失、stat 失败、顶层非对象或已知字段类型错误保留上次成功配置并告警；`reload()`/`reload_if_changed()` 只有成功才替换；`get_env()` 类型安全）；`credential_keys` kid 严格规范化与离线扫描共用材料校验 |
| `src/kernel/security_rotation/` | 多域自动轮换组件（`key_rotation` 策略含 `mode`/`propagation_seconds`；首轮基线、宽限 `retire_after`、prune、原子写/备份/锁、调度线程；`single_host` 本地原子、`shared` DB leader 锁 + 两阶段 stage/pending/finalize 与崩溃恢复；**Round9**：leader TTL 按启用域数放大、文件锁 POSIX 失败 fail-closed、属主保留/fail-closed、锁内 mode/enabled 变化中止、pending 异常清理孤儿 staged key、`llm_broker` 默认宽限按票 TTL+余量推导（默认 70 分钟）、显式不足拒绝轮换并给 `grace_ttl_error`/`warnings`） |
| `scripts/rotate_security_keys.py` | 轮换 CLI（`--status/--rotate/--prune/--run-due/--now/--dry-run/--config/--json`；`--status` 展示 mode/armed/pending/leader/warnings；shared 两阶段；**所有动作先 `ensure_bound` 绑定 kernel ports（密钥环走 MgmtService 契约），绑定失败/PortNotBound 退出 1**；leader 忙/DB 锁异常仍 fail-safe 退出 0；`--status`/`--dry-run`/无待办不抢锁；通配 `--rotate` 全无池/缺配置/非法 mode 退出 1；shared `--prune` 无到期 key 不抢 leader；`--run-due` 未声明/非法 mode 退出 1） |
| `configs/security.example.json` | 新增 `admin_jwt` / `llm_broker` 轮换池配置项、`key_rotation` 策略（默认关闭、`mode=""`、`propagation_seconds=5`、`llm_broker.grace_minutes=70`）与说明 |
| `src/api/main.py` / `src/api/grape_server.py` | 启动门禁无条件校验 JWT：`user_pool_config_error()` 非空 → `JWT 密钥池配置错误：...`（任何环境拒绝启动），`validate_jwt_secret()` 失败（含生产判据无池）→ 不安全报错；生产判据下 `admin_jwt_startup_error()` 与 `credential_keys` 校验同 errors 聚合；lifespan 启动/停止轮换调度器 |
| `src/api/deps.py` | `require_admin` 改用 `get_admin_auth_state`，查库失败 503 |
| `src/domains/mgmt/admin/db.py` | `get_admin_auth_state`、`verify_admin_password_by_id` |
| `src/domains/mgmt/admin/routes.py` | `ResetPasswordBody.admin_password`；路由二次确认、限流与审计（缺失/错误/限流，含 `ip` 与 `reason`）；`admin_refresh` 统一走 `get_admin_auth_state` |
| `src/domains/mgmt/auth/audit.py` | `EVENT_TYPES` 登记 `admin_password_reset_reauth_failed` |
| `src/api/frontend/app/src/views/AdminView.vue` | 重置密码弹窗加管理员密码输入；关闭弹窗清空 |
| `src/api/frontend/shell/locales/{en,zh}/admin.json` | 管理员密码确认输入框文案 |

**测试用例位置与覆盖点**：

- `tests/api/test_admin_jwt_separation.py`：用 `JWT_SECRET` 伪造的 admin access/refresh token 被拒（场景 1、2）；
  admin token 签发/验签往返（场景 3）；`admin_refresh` 在账号不存在、版本失效、查库异常下的状态码与
  `error_code`（场景 4、5 的刷新链路）；`admin_jwt` 轮换池签发带 `kid` 与池优先于 env（场景 11）、旧 kid
  保留/移除（场景 12）、未知 `kid` / 用 env 密钥伪造的带 `kid` token 拒绝（场景 13）、env-only 中间版本
  的旧无 `kid` token 兼容与生产无 env 拒绝（场景 14）、非法池配置拒绝且不回退 env（场景 15）。
- `tests/api/test_security_review_fixes.py`：`admin_jwt_startup_error` 覆盖池合法、`kid_current` 缺失或不在池、
  格式非法/短密钥、复用 `JWT_SECRET` 或 `jwt.secret_keys`、池 + 弱/复用 env 拒绝、无池无 env 生产报错
  （场景 15 的启动门禁侧）。
- `tests/api/test_admin_jwt_separation.py`：除既有池/轮换/未知 kid 用例外（场景 11-15），Round9 新增
  运行时材料校验用例（场景 19）：`test_admin_runtime_hot_reload_rejects_pool_reusing_jwt_secret`、
  `test_admin_runtime_rejects_env_reusing_jwt_secret`、`test_admin_runtime_rejects_admin_pool_reusing_jwt_pool`、
  `test_admin_runtime_material_validation_cached_and_invalidated`；以及解析/校验缓存用例。
- `tests/kernel/test_user_jwt_pool_validation.py`：池非法 fail-closed、短 secret kid 验签拒绝/≥32 旧 kid
  可验、**生产判据（含 DB/主机 prod 标记）无池禁止签发**、非生产无池 env/随机回退不变、热加载好→坏→好、
  mgmt 启动门禁在 dev/production 均报池错误/生产无池拒绝（场景 17、18）。
- `tests/kernel/test_security_hot_reload.py`：`security.json` 创建/修改/删除热加载、`reload()` /
  `reload_if_changed()`、**last-known-good（坏 JSON/删除/读取失败/字段类型错误保留旧配置并恢复；生产
  JWT 池不被清空降级）**；用户 JWT / 管理端 / LLM broker 池热更新（场景 16）。
- `tests/kernel/test_security_key_rotation.py`、`tests/api/test_security_rotation_wiring.py`：自动/手动轮换、
  mode 校验、shared leader/两阶段/pending 恢复、宽限与 prune、备份/锁/原子写、CLI 退出码；`main.py` /
  `grape_server.py` lifespan 启停调度器（场景 16；详见 `docs/security/key-rotation.md` §10）。
- `tests/mgmt/test_admin_whitelist_user_crud.py`：`TestResetPasswordStepUp` 覆盖缺字段 422、空白串 403、错误密码
  403，并断言 `audit_logs` 新增 `admin_password_reset_reauth_failed` 行（`ip` 非空、`detail.reason` 匹配）
  （场景 6-8）；既有 reset-password 用例覆盖正常改密与 `token_version + 1`（场景 10）。
- `tests/test_issue_4224_admin_pwd_initial_scope.py`：覆盖 admin token 的 `token_version` 失效分支（场景 4）与
  正常签发/刷新（场景 3）。
- `tests/mgmt/test_admin_whitelist_user_crud.py`：`TestAdminLoginThrottleIdentifier` 覆盖 `Admin`/`admin` 大小写
  变体共享同一账号限流桶，以及受信代理下 `get_client_ip` 取 `X-Forwarded-For` 首段。
- 场景 4/5 的 **access** 链路账号不存在与查库异常分支、场景 9（限流 429）尚未纳入自动化用例，发布前需按上述期望做集成验证（refresh 链路已覆盖）。

## 5. 上线关注点

1. **配置与发布顺序**：生产判据下管理端密钥必须显式配置——首选 `configs/security.json` 的
   `admin_jwt.secret_keys` + `kid_current`（轮换池，每个 secret ≥32 字符且不得复用 `JWT_SECRET` /
   `jwt.secret_keys`；`secret_keys` 非空时 `kid_current` 必须在池内）。`ADMIN_JWT_SECRET`（env，≥32 字符且
   不得复用）是可选兼容回退：**首次上线直接用池时可省略**；仅已部署过 env-only 中间版本（或测试/开发）的
   环境需要它来验无 kid 旧 token。两者都无时签发/验签 fail-closed（启动门禁 + 登录报错）；已设置的 env
   即使池已配置也做弱/复用校验。`admin_jwt` 池 / `key_rotation` 策略约 1s 内热生效（env 变更仍需重启）。
   轮换按「加新 kid → 切 `kid_current` → 旧 token 过期 → 移除旧 kid」执行，可手动（CLI `--rotate
   admin_jwt`）或开启 `key_rotation.domains.admin_jwt` 自动轮换（默认关闭；首轮只写基线；宽限默认
   `grace_days=30` 覆盖 refresh；自动轮换需显式 `mode`，多主用 `shared` 且共享同一份 `security.json`；
   详见 `docs/security/key-rotation.md`）。
2. **前端同步发布**：管理台需与后端同步发布；旧版前端或旧浏览器缓存缺少 `admin_password` 字段会得到 422。
3. **token 失效面**：本分支之前 admin token 用用户 JWT 密钥签名，首次升级后旧 admin token 全部失效
   （需重登）——首次上线直接配池即可，无需 env。仅 env-only 中间版本的无 kid 旧 token 在保留
   `ADMIN_JWT_SECRET` 期间可验（旧 refresh 使用后换发带 kid 新 token）；env 撤掉或旧 token 过期后需重登。
   轮换移除旧 kid 也会使该 kid 的 token 失效。需提前告知管理员。
4. **step-up 形式与 MFA**：当前要求管理员明文密码经 HTTPS 传输；系统尚无已实现的 TOTP/MFA，上线前需确认安全策略
   接受该形式。后续上 MFA 时把管理员密码校验替换为 TOTP 二次验证即可，接口形状不变。
5. **限流口径**：step-up 限流复用存量 `login_throttle`（admin id + IP 维度），`ip` 取自 `get_client_ip(request)`
   （`TRUSTED_PROXY_IPS` 命中时取 `X-Forwarded-For` 首段，否则 socket 对端）；部署在反向代理后时需配置
   `TRUSTED_PROXY_IPS`，否则多个来源可能共用同一 IP 桶。admin 登录的账号维度 identifier 为
   `admin:<去空白小写用户名>`（与 `admin_accounts` 的 `LOWER(username)` 查询一致），失败审计的 `detail.identifier`
   记录同一归一化键；其余限流行为沿用存量实现。
6. **范围**：本分支仅覆盖管理端 JWT 密钥分离、用户 JWT 池严格校验与 reset-password 二次确认；其它安全
   风险另行跟踪。本方案不能替代对其它风险项的修复，也不能替代对已泄露凭据的轮换。
7. **用户 JWT 池、管理端运行时材料与启动门禁**：
   * 生产判据 = `is_production()` 或 DB/主机 prod 标记；命中且无 `jwt` 池 → 禁止签发（强 `JWT_SECRET`
     也不放行）、生产启动门禁要求配置池；池非法时签发 fail-closed、mgmt 启动门禁在**任何环境**拒绝
     启动（§1.4）。池内 <32 的 kid 验签直接拒绝；≥32 旧 kid 可验；无 `kid` 旧 token 保留 env
     `JWT_SECRET` 回退（生产下不能据此签发）。
   * 管理端运行时（签发/验签/热加载）复用 `admin_jwt_config_error`：池/env 复用 `JWT_SECRET` 或
     `jwt.secret_keys`、env 过短、生产无池无 env 均拒绝；热改池为复用材料后签发抛错、旧/伪造 admin
     token 验签拒绝（§1.2(a)）。`ADMIN_JWT_SECRET` 作为有效独立 env 回退仍保留。
   * `security.json` 读取失败/坏 JSON/字段类型错误 → last-known-good（保留上次成功配置，不清空/不降级）；
     首次启动无 last-good 的边界与生产标记兜底见 `docs/security/key-rotation.md` §6。`JWT_SECRET` 仍
     用于历史无 `kid` token 兼容与 011 迁移环境，改它需重启；池/`key_rotation` 热加载。
   * 启动门禁只在 mgmt（`main.py`/`grape_server.py`）；runtime/event/insight 不跑门禁，坏配置会在首次
     签发/验签或首次读写凭据时失败，上线前需逐进程核对 `security.json`/env 一致（完整清单见
     `docs/security/key-rotation.md` §9 与 `docs/security/credential-key-separation.md` §3.5）。
