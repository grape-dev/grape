# Issue #4351 · 方案设计（plan）

## 1. 改动总览

```
mgmt/user/db.py            + global_bot_token_source(provider)       ← 来源显式化（单一判定，供告警/回执引用）
mgmt/public/__init__.py    + global_bot_token_source 导出             ← 域外唯一入口（不得直连 mgmt.user.db）
kernel/token_resolver.py   GlobalBotToken._warn_missing               ← D91 告警按 (provider, repo_key) 窗口去重
api/git_repo_api.py        _repo_token 424/502 分流 + _vcs_req 401/403 error_code
docs/issue-4351/*.md       需求 / 方案 / 任务拆解
tests/...                  3 条路径回归
```

不改动：`GlobalBotToken._fetch` 的取值链序、`get_global_bot_token_for` 的解析序、admin 平台 bot 写口、settings 凭据路由。

## 2. 来源显式化（`global_bot_token_source`）

在 `src/domains/mgmt/user/db.py` 新增，与 `get_global_bot_token_for` **同序同判据**（不新增第二套优先级）：

| 返回值 | 判据 |
|--------|------|
| `platform_row` | `grape_t_repo_platforms.bot_token_enc` 有值且可解密（D110 真源） |
| `meta` | meta `global_bot_<provider>_token` 有值 |
| `file` | 种子文件 `<provider>.token` 有值且 `global_bot_token_migrated != "1"`（迁移窗口） |
| `platform_row_undecryptable` | 平台行 `bot_token_enc` **有密文但解密失败**（复用既有 `global_bot_token_decrypt_failed` 判据）；只在前三级都拿不到 token 时才判，故 `meta`/`file` 有值时不误报 |
| `none` | 三处皆空 —— 路径 A 仓库必然无可用凭据 |

只在 token 为空时被调用，用于把「静默空串」写成可归因结论（运维据此区分「没配」与「配错/被清」）。
mgmt 域外消费一律经 `src.domains.mgmt.public.global_bot_token_source`（跨域直连 `mgmt.user.db` 违规）。

## 3. 告警去重（`GlobalBotToken._warn_missing`）

- 复用 `src/kernel/log_dedupe.WindowDeduper`（#3759 已验证：固定窗口、线程安全、时钟可注入）。
- key = `f"{provider}:{repo_key}"` —— 与验收「按 (repo, provider) 去重」一一对应。
- 窗口默认 3600s，`GRAPE_GLOBAL_BOT_MISSING_WINDOW_SECONDS` 覆盖（测试用假时钟 + 可注入窗口）。
- 窗口内首条：完整告警（含 provider / repo_key / 来源链结论 / 管理面配置入口）。
- 窗口内后续：只 `debug` 级计数，不再 WARNING。
- 窗口滚动：先补一条「上一窗口另有 N 次已折叠」汇总，再输出新首条 —— 保观测、不刷屏。
- 路径 B 仓库仍按原语义直接返回空串（不告警），去重器不参与。

## 4. 写失败可归因（`src/api/git_repo_api.py`）

`_repo_token` 的失败分三档（原实现全折叠成一句 502）：

| 场景 | HTTP | `error_code` | 额外字段 |
|------|------|--------------|----------|
| 链上抛异常（读库/造 provider 失败） | 502 | `CREDENTIAL_RESOLVE_FAILED` | `provider` / `repo_key` |
| bot + 用户链均返回空 | 424 | `CREDENTIAL_NOT_CONFIGURED` | `provider` / `repo_key` / `credential_source` |
| 上游 401/403 | 401/403（原样透传） | `TOKEN_PERMISSION_INSUFFICIENT` | 上游 message（既有脱敏口径） |

- 424 与 `GET /api/repos/{owner}/{repo}/git-credential` 的既有 424 + `CREDENTIAL_NOT_CONFIGURED` 同口径：**符号码统一在 `error_code` 字段**（两端同名同值），`code` 各端保留既有形态（本端 int 状态码、git-credential 端语法码），既有 `detail["code"]` 断言不变。
- 502 同样在 git-credential 端补 `error_code=CREDENTIAL_RESOLVE_FAILED`，使两端的失败分档只用一套符号码。
- 403/401 加 `error_code` 是**增量字段**，上游状态码与 message 语义零变更（#549/#558 契约保持）。
- 不改 `_repo_token` 的身份门禁（仅接受 `tk_`/`tko_`，用户级 Key 403）——越权边界原样保留。

## 5. 测试（3 条路径）

1. `tests/mgmt/test_issue_4351_global_bot_source.py`：平台行 / meta / 文件 / 无 四档判定 + `gitee`/`gitlab` provider 泛型（证明「全局 bot 出口对新平台生效」）。
2. `tests/kernel/test_issue_4351_global_bot_missing_dedupe.py`：1h 窗口 N 次调用只 1 条 WARNING；窗口滚动 `folded=N` 汇总；`(provider, repo_key)` 隔离；告警文案含来源结论；`reset` 钩子可复位。
3. `tests/api/test_issue_4351_comment_credential_receipt.py`：无凭据 → 424 `CREDENTIAL_NOT_CONFIGURED` + `credential_source`；上游 403 → `TOKEN_PERMISSION_INSUFFICIENT`；链上异常 → 502 `CREDENTIAL_RESOLVE_FAILED`。

回归面：`tests/kernel/test_d37_token_resolution_unify.py`、`tests/runtime/test_s118_strategy_path_tiering.py`（D91 告警首条必须仍在）、`tests/runtime/test_fail_comment_token_unify.py`、`tests/api/test_issue_2324_merge_readiness.py`。

## 6. 风险

| 风险 | 影响 | 缓解 |
|------|------|------|
| 去重掩盖真实故障 | Med | 窗口滚动补 `folded=N` 汇总 + 窗口可配；巡检面（`bot_token_health`）仍在写 `error_type=config` |
| 424 换掉 502 影响既有调用方 | Med | 仅「全空且无异常」一档改码（与 git-credential 同口径）；异常档仍 502；实测无测试断言旧文案 |
| 新增 `error_code` 破坏 detail 等值断言 | Low | 仅新增键，不改既有键值；已检索 `tests/` 无对 `_vcs_req` detail 的等值断言 |