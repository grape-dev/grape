# Task: Issue #5261 — 改密弹窗自动填充误报与失败原因不可区分

> 承接 `spec.md` / `plan.md`。逐项勾选在实现与验证完成后进行。

## T1 后端错误码（Required）

- [ ] `grape_auth.py::change_password` 当前密码不匹配分支 detail 补 `error_code: "PASSWORD_INVALID"`
- [ ] 状态码 400 与 `message: "当前密码错误"` 保持不变（向后兼容）
- [ ] 新密码同值/复杂度失败分支**不**加该码（语义不同，避免前端误映射）

## T2 前端自动填充守卫（Required）

- [ ] 新增 `attachPwdAutofillGuard(root, inputSel, hintSel, opts)`：挂载置空 + 状态机
- [ ] 判据：`input.isTrusted === false`；首个 `input` 早于用户 `focus`；挂载后 50/300/800ms 巡检 `value` 非空且未输入
- [ ] 自动填充 → 框下提示条（`autofill_password_hint`）+ 一键清空（`autofill_clear`）
- [ ] 一键清空为程序化置空且屏蔽自身 `input` 事件，清空后焦点回到输入框
- [ ] 受信输入后提示隐藏、`typed = true`

## T3 改密弹窗接入（Required）

- [ ] `cpCurr` 框后渲染提示条容器（默认隐藏，无 CSS 新增）
- [ ] 提交 gate：`!typed` → `please_fill_all`，且位于 `G.API.post('/auth/change-password'` 之前
- [ ] catch 分支：`error_code === 'PASSWORD_INVALID'` → `err_password_autofill` 引导文案；无码回退 `e.message`
- [ ] 手输正确/错误密码、粘贴、清空重填行为与现状一致

## T4 同族对齐（Required，Optional 项按 Spec 落实）

- [ ] 更换邮箱二次认证密码框（`ceCurPwd`）接入守卫（仅提示与清空，不改提交条件）
- [ ] 查看明文凭据弹窗密码框接入守卫（同上）
- [ ] 三弹窗手输行为不变

## T5 i18n（Required）

- [ ] `locales/zh/app.json` + `locales/en/app.json` 新增 `autofill_password_hint` / `autofill_clear` / `err_password_autofill`
- [ ] `AccountView.vue` DEFAULTS 同步 zh 兜底串
- [ ] zh/en 键集合一致

## T6 测试（Required）

- [ ] `tests/mgmt/test_issue_5261_password_autofill.py`：当前密码错误返回 400 + `error_code=PASSWORD_INVALID`；其余失败分支无该码；成功路径不受影响
- [ ] `tests/js/test_issue_5261_password_autofill.js`：静态断言 T2/T3/T4/T5 关键结构
- [ ] 现有 `tests/mgmt/test_grape_auth.py` 与 `tests/js/test_issue_3469_change_email.js` 不回归

## T7 棘轮重算（Required）

- [ ] `scripts/recompute_frontend_bundle_ratchet.py` 重算 chunk 源指纹与页面版本
- [ ] `test_frontend_cache_version_ratchet.py` 同步页面版本冻结值
- [ ] `test_i18n_locale_cache_ratchet.py`：语言包指纹 + `index.html` cacheVer
- [ ] `test_frontend_chinese_literal_ratchet.py`：AccountView 现状重刷并注明原因

## T8 收尾

- [ ] 五轴自审查（正确性/安全/性能/可维护性/测试）
- [ ] 原子提交 + 推送 `feat/issue-5261`
- [ ] PR（base `arch-weekly-11-yaw`）+ Issue 评论 + A2A qa