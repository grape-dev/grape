# Task: Issue #4481 任务拆解

- [x] T1 验证码场景：`verification.SCENES += beta_apply`；更新 SCENES 断言。
- [x] T2 表与迁移：`grape_t_beta_apply_email` DDL（UUID 主键、唯一键、状态/时间列）
      + `db_setup._NEW_TABLES` + `migrations/beta_apply_email_table.py`（注册 202611280001，
      mgmt 域，post_check）+ `configs/table_ownership.json`。
- [x] T3 领域服务 `auth/beta_apply_email.py`：记录、30 天查询、状态标记、同步
      （成功/冲突/占用/未验证/过期分支），审计 `beta_apply_email_sync`。
- [x] T4 settings 路由：`/beta-apply/send-code`；submit 的 code 预校验/转发/消费/留痕。
- [x] T5 grape_auth：建号/登录 4 个成功点同步；`/auth/me` 增加状态字段。
- [x] T6 前端：BetaApply.vue、shell app.js、AccountView.vue、zh/en 语言包。
- [x] T7 测试与门禁：新增后端用例；`pytest tests/mgmt` 相关子集；i18n 检查。

## 复审修复（PR #2378：1 Critical + 3 Required）

- [x] T8 所有权闸：`sync_beta_apply_email` 以 OAuth 平台回传邮箱为唯一凭据
      （不一致 → `conflict(oauth_email_mismatch)` 不改写；缺失 → `pending` 不绑），
      4 个 OAuth 成功点传 `user_info`/`state_data` 邮箱；`status_reason` 列区分成因，
      `oauth_email_mismatch` 记录不回 `/auth/me`。
- [x] T9 `/beta-apply/submit` 滥用防护：进程内频率闸（IP 20/10min、平台+账号名 5/10min）
      + 仅对格式合法邮箱留痕。
- [x] T10 发码故障分流：`RATE_LIMITED`/`IP_LIMITED`→429、`CODE_SEND_FAILED`→502、
      `CODE_STORE_FAILED`→503、未知码→502（不再用 429 兜底）。
- [x] T11 IP 解析收敛：`auth/client_ip.get_client_ip` 唯一实现，
      `grape_auth._get_client_ip` 薄委托。
- [x] T12 门禁证据与契约副本：`GRAPE_SOURCE_COMMIT=<修复提交>` 重建
      `shell/openapi.json`；证据见 `docs/issue-4481/verification.md`。
