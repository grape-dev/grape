# Issue #4351 · 需求文档（spec）

## 1. 问题

`grape-dsh`（`gitlab:grape-dev/grape-dsh`、`gitee:grape-dev/grape-dsh`）在生产 1 小时窗口内：

| 现象 | 观测 |
|------|------|
| 路径 A（无仓库 bot 卡、走全局身份）拿不到全局 bot token | `global bot token missing for provider=gitlab/gitee` × 54 条/小时 |
| 评论 / Issue 读写失败 | `/api/git-repo/.../pulls/{n}/comments` 403 × 53、`/issues/{n}/comments` 403 × 22 |
| 缺凭据不可归因 | `_repo_token` 失败只有一句 `502 <p> 仓库 token 解析失败`，无法区分「没配凭据」与「凭据无权限」 |

## 2. 目标

1. **告警不再刷屏**：缺全局 bot token 的告警按 `(provider, repo_key)` 去重，1 小时窗口只留 1 条（窗口滚动时补一条上一窗口汇总）。
2. **空串不再静默**：`GlobalBotToken._fetch` 拿到空串时，把「路径 A 全局 bot 凭据来源链查过哪几处」写进告警，来源显式化（平台行 → meta → 种子文件 → 无）。
3. **失败可归因**：git-repo 评论/Issue 写接口在无凭据时返回可判定错误码 `CREDENTIAL_NOT_CONFIGURED`（424）；上游 401/403 返回 `TOKEN_PERMISSION_INSUFFICIENT`（403），两者可区分。

## 3. 非目标（Out of Scope）

- 跨 provider 扇出与 404 负缓存 → #4343 承接，本条不改造扇出逻辑。
- gitcode/github 既有凭据路径行为（仅做兼容扩展，不改语义）。
- 用户面（`PUT /api/settings/credentials` 的 `platform_tokens`）新增「全局 bot token」写入通道 —— 见 §5 决策。

## 4. 现状核对（2026-11-25，代码实测）

| 事实 | 证据 |
|------|------|
| 全局 bot 凭据**读**链已是 provider 泛型 | `src/domains/mgmt/user/db.py:5860 get_global_bot_token_for`：`_platform_bot_token(provider)` → meta `global_bot_{provider}_token` → 种子文件（D110）；`tests/runtime/test_fail_comment_token_unify.py:46-48` 已断言 `gitee/gitlab` meta 键派生 |
| 全局 bot 凭据**写**口已是 provider 泛型（admin） | `src/domains/mgmt/admin/repo_platform_routes.py:203 PUT /api/admin/repo-platforms/{provider}/bot`：验证 token → `bot_token_enc` 加密入库 → 轮换传播 |
| 平台卡已就位 | `configs/platforms/gitlab.json`、`gitee.json`（`global_bot_meta_key` 缺省派生 `global_bot_<p>_token`） |
| 巡检已覆盖新平台 | `src/domains/runtime/engine/bot_token_health.py:_verify_bot_token` 走 `get_global_bot_token_for`，缺 token 记 `error_type=config` |
| 真正的缺口 | 告警无去重（D91 每次调用一条）；`src/api/git_repo_api.py:508` 失败回执不可归因 |

结论：凭据出口本身已存在且泛型，本条**不重复造出口**，而是把「缺失」变成可归因、可收敛的观测与回执（Spec Scope 第 3/4 条 + 验收第 2/4 项）。

## 5. 关键决策

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 全局 bot token 写入通道 | 用户面 `settings.platform_tokens` 增 `bot_tokens` / 仅管理面 | **仅管理面** | 全局 bot token 对**所有**路径 A 仓库生效；放到用户面等于任意内测白名单用户可冒充平台 bot（越权）。Spec 决策表允许「二者其一」，Open Questions 亦允许按 Scope 第 4 条显式定义来源 |
| 缺凭据回执状态码 | 502 / 424 | **424** | 与既有 `GET /api/repos/{owner}/{repo}/git-credential` 同口径（`src/domains/mgmt/routes/repos.py:3663` 424 + `CREDENTIAL_NOT_CONFIGURED`）；502 保留给内部解析异常 |
| 告警去重实现 | 新写节流器 / 复用 | **复用 `src/kernel/log_dedupe.WindowDeduper`** | 已有单测与 #3759 线上验证；窗口可注入假时钟，测试不 sleep |
| 去重窗口 | 60s / 3600s | **3600s 默认**，`GRAPE_GLOBAL_BOT_MISSING_WINDOW_SECONDS` 可覆盖 | 验收口径即「1 小时窗口 0~1 条」 |

## 6. 验收

- 1h 窗口内 `global bot token missing` ≤ 1 条/`(provider, repo_key)`（窗口滚动补 `folded=N` 汇总，不丢观测）。
- 缺凭据写评论：HTTP 424 + `error_code=CREDENTIAL_NOT_CONFIGURED` + `credential_source`（platform_row/meta/file/platform_row_undecryptable/none）。
- 来源只能是四档判定 + 两档失败态：`none` **仅**表示「三处皆空」；平台行有密文但解密失败必须报 `platform_row_undecryptable`（复审 Required，不得与「没配」混为一档）。
- 424/502 的符号码统一落在 `error_code` 字段（git-credential 端与 git-repo 写失败回执同名同值），两端既有 `detail.code` 形态各自保留。
- 凭据无权限：HTTP 403 + `error_code=TOKEN_PERMISSION_INSUFFICIENT`。
- 现有测试全过；新增 3 条路径回归（凭据来源解析 / 告警去重窗口 / 写失败回执）。