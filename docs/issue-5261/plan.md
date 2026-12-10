# Plan: Issue #5261 — 改密弹窗自动填充误报与失败原因不可区分

> 承接 `spec.md`。任务类型：bug 修复（跨前端交互 + 后端响应字段），复杂度：中等（两文件主改 + 同族复用 + 棘轮重算）。

## 改动点与策略

| # | 位置 | 改动 | 验证 |
|---|------|------|------|
| 1 | `src/domains/mgmt/routes/grape_auth.py` `change_password` 当前密码不匹配分支 | detail 补 `error_code: "PASSWORD_INVALID"`，状态码/文案不变 | pytest：失败响应含该码；成功/其它失败分支不受影响 |
| 2 | `src/api/frontend/app/src/views/AccountView.vue` 新增 `attachPwdAutofillGuard()` + 提示条渲染 | 挂载置空、三重自动填充判据、提示 + 一键清空、`typed` 状态 | node 静态断言：初始置空/`isTrusted`/focus/巡检/清空/提示 key |
| 3 | 同上 `showChangePassword()` 提交 gate | `!state.typed` → `please_fill_all`，不提交 | 静态断言：gate 在 `G.API.post('/auth/change-password'` 之前 |
| 4 | 同上改密 catch 分支 | 优先 `error_code` 映射（`PASSWORD_INVALID` → 引导文案），无码回退 `message` | 静态断言：映射表含 `PASSWORD_INVALID` 且 catch 不使用裸 `e.message` |
| 5 | `renderChangeEmailFactor`（`ceCurPwd`）、查看明文凭据弹窗密码框 | 复用守卫（同族对齐，手输行为不变） | 静态断言：两处均挂守卫；手输路径不引入 gate 阻断 |
| 6 | `shell/locales/{zh,en}/app.json` | 新增 `autofill_password_hint` / `autofill_clear` / `err_password_autofill` | 键集合 zh/en 一致 |
| 7 | 棘轮 | 重算 `test_frontend_bundle_source_ratchet`（脚本）、`test_frontend_cache_version_ratchet`、`test_i18n_locale_cache_ratchet`（cacheVer + 指纹）、`test_frontend_chinese_literal_ratchet`（AccountView 现状重刷） | 对应 4 个守卫测试转绿 |

## 设计要点

1. **不改校验逻辑**：后端仅补字段；前端只在「自动填充」判据命中时新增提示与拦截，受信手输路径行为与现状一致。
2. **保护密码管理器用户**：要求「一键清空」后再手输才可提交，提示文案明确告知原因（可见即无感变可感）。
3. **同族弹窗**：只加检测与提示，不改这些弹窗的提交条件（避免超出验收范围的行为变更）；改密弹窗是唯一带 gate 的入口（对应「未主动输入禁止提交」）。
4. **缓存棘轮**：改 `.vue`/locale 必须按仓内脚本重算指纹与抬版本，否则老客户端吃旧 chunk/旧语言包。

## 提交粒度（原子提交）

1. `fix(mgmt): #5261 change-password 当前密码失败补 error_code=PASSWORD_INVALID`
2. `fix(frontend): #5261 改密弹窗当前密码自动填充可见可覆盖 + 提交 gate + 错误码引导`
3. `fix(frontend): #5261 同族弹窗（改邮箱二次认证/查看明文）复用自动填充守卫`
4. `test: #5261 覆盖 error_code 与提交 gate + 前端棘轮重算`

## 验证矩阵

- `python3 -m pytest tests/mgmt/test_issue_5261_password_autofill.py -q`
- `python3 -m pytest tests/api/test_frontend_bundle_source_ratchet.py tests/api/test_frontend_cache_version_ratchet.py tests/api/test_i18n_locale_cache_ratchet.py tests/runtime/test_frontend_chinese_literal_ratchet.py -q`
- `node tests/js/test_issue_5261_password_autofill.js`
- `python3 -m pytest tests/mgmt/test_grape_auth.py tests/js -q`（回归）
- `python3 scripts/check-arch.py`、`make lint`（如可用）

## 风险与回退

- 检测误判 → gate 兜底「请填写完整」，不产生错误提交；如线上仍报「当前密码错误」，走 `error_code` 引导文案二次兜底。
- 棘轮改动仅抬版本/重冻指纹，不改守卫判据语义。