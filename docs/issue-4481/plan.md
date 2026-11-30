# Plan: Issue #4481 实现方案

## 依赖关系

`BetaApply.vue` / 壳弹窗 → `/api/settings/beta-apply/send-code` / `submit`
→ `verification`（beta_apply 场景）+ `email_service`
→ `beta_apply_email.record_application`（仅已验证）
→ Admin Console 审批通过 → OAuth 白名单放行建号/登录
→ `beta_apply_email.sync_beta_apply_email` → `grape_account_db.update_email`
→ 账号安全邮箱 / 邮箱登录 / 找回密码。

## 实施顺序

1. `verification.SCENES` 新增 `beta_apply`（限额沿用既有策略）。
2. `schema_ddl._BETA_APPLY_EMAIL_DDL` + `db_setup._NEW_TABLES` + 注册式迁移
   `202611280001`（建表 + post_check，mgmt 域）+ `configs/table_ownership.json`。
3. `auth/beta_apply_email.py`：写入/查询/标记/同步（领域服务，SQL 单点）。
4. `routes/settings.py`：发码 + submit 增加 code 校验、转发成功后消费、留痕。
5. `routes/grape_auth.py`：4 个 OAuth 成功点 fail-safe 同步；`/auth/me` 状态。
6. 前端三处 + 语言包。
7. 测试：`tests/mgmt/test_issue_4481_beta_apply_email.py`；更新 SCENES 断言。

## 失败语义

- 发码/校验失败：结构化 `error_code`（RATE_LIMITED/IP_LIMITED/CODE_SEND_FAILED/
  CODE_STORE_FAILED；校验侧 CODE_INVALID/CODE_EXPIRED/CODE_NOT_FOUND/CODE_USED）。
- 转发失败：不消费验证码、不写留痕，原样回传上游结果供重试。
- 同步失败：仅 WARNING 日志，绝不阻断登录。
