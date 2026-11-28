# Spec: Issue #4481 — 申请内测优化（申请邮箱验证 + 同步账号安全邮箱）

> 目标开发分支：`weekly-13`｜本文件为仓库内实现索引副本（Issue 已发布 Spec 评论）。

## Objective

1. 系统邮件服务已配置时，内测申请邮箱必须先通过验证码校验才能提交；未配置时跳过并明确提示。
2. 申请通过并建号后，把申请时已验证的邮箱同步到账号安全邮箱（`grape_accounts.email`），
   `email_source='user'`、`email_verified=1`、`email_is_placeholder=0`，可用于邮箱登录/找回密码。
3. 账号已有其他真实邮箱、申请邮箱已被其他账号占用时**不覆盖**并给出提示。

## Scope

### In Scope

- 验证码场景 `beta_apply`（复用 `auth/verification.py` 的限流/有效期/哈希落库）。
- `POST /settings/beta-apply/send-code`：按 `is_email_configured()` 分支（发码 / 跳过提示）。
- `POST /settings/beta-apply/submit`：可选 `code`；已配置时预校验 → 转发 → 成功后消费；
  转发失败不烧码；未配置跳过校验并在响应回传 `email_verified=false`。
- 申请邮箱留痕表 `grape_t_beta_apply_email`（`(account_type, account_name_key)` 唯一，
  status=`pending/synced/conflict`，30 天 TTL 由查询条件表达）。
- OAuth 建号/登录后按 `provider + lower(external_login)` 认领同步；`/auth/me` 返回
  `beta_apply_email_status`（脱敏邮箱 + 状态）。
- 前端：`BetaApply.vue`、壳弹窗 `shell/js/app.js`、`AccountView.vue`、中英文语言包。

### Out of Scope

- Admin Console 审批界面/流转（沿用现有转发接口契约）。
- 存量申请记录回填（仅上线后的新申请生效）。
- 重做 #3469 的验证码链路，只复用。

## Design Decisions

| 决策 | 选择 | 理由 |
|------|------|------|
| 验证开关 | 跟随 `is_email_configured()` | 与账号安全侧（R7/R14）同口径；无邮件服务时不堵死申请 |
| 关联键 | `provider + lower(accountName)` | 申请表单已有平台与用户名，Admin Console 无需改接口 |
| 同步时机 | OAuth 建号成功 + 已有账号登录后 | 审批在 Admin Console，Grape 可观测信号=白名单放行后的建号/登录 |
| 验证码消费 | 预校验（consume=False）→ 转发成功 → 消费 | Admin Console 瞬时失败不烧用户验证码 |
| 表名/主键 | `grape_t_` 前缀 + Python 生成 UUIDv7 | 主控新增表规范（A6/A12）；spec 里的 `beta_apply_email` 按仓库规范加前缀 |
| 冲突 | 保留已有真实邮箱，记录标 `conflict` | 满足「不静默覆盖」，避免错误换绑 |
| TTL | 30 天 | 降低陈旧邮箱被误绑风险 |

## Pending decisions

架构守护 3.0（PR #2513 head 2159bdc2）B2 复核要求登记：

- `_SUBMIT_MAX_PER_IP = 20`、`_SUBMIT_MAX_PER_ACCOUNT = 5`
  （`src/domains/mgmt/routes/settings.py`，提交频率闸）
  <undecided: 需线上申请提交量分布与恶意刷量基线的观测数据>。
  当前为策略上界：窗口 600s 对齐 `verification.WINDOW_SECONDS` 既有值，
  两个限值是匿名入口唯一滥用防线——调松到实际刷量之上等于没有闸，
  调紧到正常申请量之下会误伤真实申请人。观测数据到位后收敛为最终值，
  调整前后须以数据回归，不得凭直觉改。

另：A3（50tps）/A4（<200ms）压测实测、A13 Traces/Profile 平台级接入为
平台级欠账，不随本单闭环（架构守护终轮「待决策清单」第 2~4 条）。
