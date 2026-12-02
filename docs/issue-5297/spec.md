# Issue #5297 Spec — 内测申请账号真实性校验 + 四平台收敛

## 目标
内测申请表单对所填平台账号名做真实性校验：账号不存在时前端禁用「申请」、服务端提交闸
拒绝（不转发、不烧验证码、不留痕）；平台下拉只保留已配置渠道，gitcode/github/huawei/gitee
四平台可选可提交。

## 现状
- 平台下拉已由 `/api/auth/providers` 渠道目录动态渲染，`configs/oauth-providers.json`
  已含四渠道，但未按 `configured` 过滤。
- 账号名仅前端非空校验 + 服务端频率闸/邮箱验证码，均不校验平台账号是否存在。

## 方案
1. `providers.check_login_exists(provider, login)`：渠道卡 `existence_url`（`{login}` 占位）
   匿名探测；404/410 或 200+`NOT_EXIST`（含 gitcode 的 `error_code_name`/`error_message`）
   → `not_found`，429/超时/无端点 → `unknown`，超时 ≤3s。gitcode/github/gitee 声明端点；
   huawei 无匿名端点 → 恒 `unknown`（fail-open）。
   200 响应判定顺序：先看 `id`/`login`/`user_name` 身份字段 → `found`；无身份字段才扫
   `message`/`error`/`code`/`error_code_name`/`error_message` 等错误类字段的「不存在」标记
   判 `not_found`，**不扫描 `bio`/`company`/`description` 等资料自由文本**（避免真实用户
   被「404 not found」「NotFound Inc.」误判）。200 但既无身份字段也无标记（如仅 `name`）
   判 `unknown`（fail-open；三平台实返 `id`，不影响验收，属相对旧实现的行为收窄）。
   gitee 组织口径：`/api/v5/users/{login}` 对组织名返回 404，故 gitee 声明
   `org_existence_url`（`/api/v5/orgs/{login}`）；用户端点 404/410 时补探组织端点，
   200 → `found`、404/410 → `not_found`、其余 → `unknown`（fail-open）。
2. 匿名只读端点 `POST /api/settings/beta-apply/check-account`：复用 `_submit_guard`
   频率闸（独立 `check-ip:` IP 桶 + `check:` 账户桶，不消耗正式提交的 `ip:`/`acct:` 配额），
   返回 `{status, provider}`，不落库。
3. `BetaApply.vue` 与 shell 主入口 `openBetaApply` 弹窗：账号名/平台变化防抖 600ms 探测；
   `not_found` 禁用按钮并提示；`unknown` 不禁用；平台下拉按 `configured` 过滤；
   提交失败按稳定 `error_code`（含 `BETA_APPLY_USERNAME_NOT_FOUND`）映射 i18n。
4. `beta_apply_submit`：转发前做存在性闸，`not_found` → 400
   `BETA_APPLY_USERNAME_NOT_FOUND`，位于验码与转发之前；`unknown` 放行。
5. zh/en `beta_apply.json` 新增校验文案键。
6. 唯一实现收口：探测逻辑只在 `src/domains/mgmt/auth/account_existence.py`；
   `providers.py` 仅做**模块级显式 re-export**（不本地 def、不用 `globals().update`
   影子回填，保证静态门禁可读且实现顺序不漂移）。合并约束：#5219（PR #2713）若带入
   同名本地 `def check_login_exists`，合入时必须删除该本地 def、改走此显式 import，
   否则 `check_duplicate_defs` / `check_f811` 门禁拦截。

## Out of Scope
- huawei 在线校验（无公开匿名端点）、Admin Console 审批侧改动、存量数据清洗。

## 验收
- 四平台可选可提交（huawei 需管理面渠道已配置）。
- 不存在账号：Vue 页与 shell 弹窗均禁用按钮；直调 submit 返回 400，且无转发/无留痕。
- 真实端点核验：gitcode/gitee/github 不存在账号均返 404，探测链路可判 `not_found`。
- 真实账号可提交；探测失败 fail-open 不阻断。
- 测试覆盖 found/not_found/unknown 三分支、频率闸、i18n 键与渠道卡。