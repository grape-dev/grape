# Spec: Issue #5261 — 修改密码弹窗「当前密码」被浏览器自动填充成旧密码，且失败原因无法区分

> 上游 Spec：Issue #5261 评论（Issue Agent 发布 Spec v2，评论 205879710）；目标分支 `arch-weekly-11-yaw`。
> 本文件为 coding 侧承接记录，范围/方案/验收与上游 Spec v2 一致，不新增需求。

## Objective

个人中心「修改密码」弹窗的当前密码框（`AccountView.vue:1033`，`id=cpCurr`，`autocomplete="current-password"`）
被浏览器密码管理器静默灌入已保存（旧）密码：用户只看到点阵、无从感知，点确认即拿旧密码提交 →「当前密码错误」。
改成功一次后再次修改仍会复现（浏览器仍填旧值），并把「没填」与「填错」压成同一句提示。

要达成：

1. 自动填充**可见、可覆盖**：当前密码框挂载即置空并标记「待用户输入」；检测到自动填充给出提示 + 一键清空；
   未发生受信用户输入前不允许提交（提示「请填写完整」而非「当前密码错误」）。
2. 失败原因**可区分**：`/api/auth/change-password` 当前密码不匹配返回 `error_code: "PASSWORD_INVALID"`，
   前端据码输出针对自动填充的引导文案，无码时回退原 `message`。
3. 同族弹窗（更换邮箱二次认证、查看明文凭据）复用同一套检测与提示，避免换入口再踩。

## Scope

### In Scope

- `src/api/frontend/app/src/views/AccountView.vue`
  - 改密弹窗当前密码框：挂载置空、自动填充检测（`isTrusted === false` 或首个 `input` 早于用户 `focus`）、
    框下提示条 + 一键清空、提交 gate。
  - 改密失败文案按 `error_code` 映射（`PASSWORD_INVALID` → 自动填充引导），无码回退 `message`。
  - 同族对齐：更换邮箱二次认证密码框（`ceCurPwd`）、查看明文凭据弹窗密码框。
- `src/domains/mgmt/routes/grape_auth.py`：change-password 当前密码校验失败分支补 `error_code: "PASSWORD_INVALID"`
  （状态码 400 与其余字段不变，对齐 `email_change.py:361` 同语义）。
- `src/api/frontend/shell/locales/{zh,en}/app.json`：新增提示/清空/引导文案键。

### Out of Scope

- 不改密码校验算法、密码复杂度策略、登录态与 token 版本逻辑（`increment_token_version` 全设备下线行为不变）。
- 不以 `autocomplete="off"` 作为唯一手段（现代浏览器普遍忽略）；不重构账号页表单结构或整体词条体系。
- 不改注销账号弹窗（`daPwd`）等其它密码框的交互。

## Technical Approach

### 自动填充守卫（前端）

新增弹窗内可复用的守卫函数 `attachPwdAutofillGuard(root, inputSel, hintSel, opts)`：

| 时机 | 行为 |
|------|------|
| 挂载 | `input.value = ''`，状态 `{typed:false, autoFilled:false, focused:false}` |
| `focus`（受信） | `focused = true` |
| `input` 且 `isTrusted === false` | 判定自动填充（脚本/管理器代填）→ `autoFilled = true`，`typed` 不置位 |
| `input` 且 `!focused`（首个 input 早于用户 focus） | 判定自动填充（Chrome 内核代填以 `isTrusted=true` 上报） |
| `input` 且 `isTrusted === true` 且已 focus | 判定用户输入 → `typed = true`，隐藏提示 |
| 挂载后短时巡检（50/300/800ms） | 个别浏览器代填不派发 `input`：`value` 非空且未输入 → 判自动填充 |
| 一键清空 | 程序化置空并屏蔽自身 `input` 事件 → 提示消失、`typed = false`，焦点回到输入框 |

提交 gate：`!state.typed` → `please_fill_all`（「请填写完整」），不把自动填充值当用户输入提交。

关键取舍：Chrome/Edge 代填常以 `isTrusted=true` 上报，故判据不是单看 `isTrusted`，
而是 `isTrusted===false` **或** 首个 `input` 早于用户 focus；检测失效时仍有 gate 兜底（最坏退化为「请填写完整」而非旧密码误提交）。

### 错误码

`grape_auth.py` 的 `if not account or not verify_password(...)` 分支 detail 补 `error_code: "PASSWORD_INVALID"`；
前端 catch 读 `e.error_code`（`shell/js/api.js` 已挂载该字段）优先命中映射，无码回退 `e.message`。

## Acceptance Criteria

- [ ] 保存过站点密码的浏览器打开改密弹窗：当前密码框不呈现为可静默提交的已填值（或填后立即提示）；
      未输入点确认得到「请填写完整」。
- [ ] 清空后手输正确当前密码 → 200 修改成功，`autocomplete` 语义不变（新密码框仍 `new-password`，浏览器更新保存的凭据）。
- [ ] 输入错误当前密码 → 响应体含 `error_code: "PASSWORD_INVALID"`，页面显示自动填充引导文案而非裸「当前密码错误」。
- [ ] 回归：更换邮箱二次认证、查看明文凭据弹窗自动填充同样提示；三弹窗手输行为与现状一致。
- [ ] 非自动填充场景（手输正确/错误）判定结果与当前完全一致，不改校验逻辑。
- [ ] 现有测试通过；新增测试覆盖 `error_code` 分支与提交 gate。

## Risks & Mitigations

| Risk | Impact | Mitigation |
|------|--------|-----------|
| 浏览器行为差异致检测失效 | Med | 三重判据（isTrusted/首个 input 早于 focus/巡检）+ gate 兜底；实测结论见 PR |
| 新增 `error_code` 被其它调用点误判 | Low | 纯增量字段，状态码不变，前端无码回退 `message` |
| 误伤正常手输用户 | Low | 仅自动填充判定时提示；受信输入即隐藏提示并放行 |
| 前端缓存棘轮 | Low | 按仓内纪律重算 chunk 源指纹 / 页面版本 / locale cacheVer |

## Open Questions

- 无。