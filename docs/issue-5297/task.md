# Issue #5297 Task Breakdown

- [x] T1 `providers.check_login_exists` + `existence_url` 渠道卡字段
- [x] T2 gitcode/github/gitee 渠道卡声明端点，huawei 保持无端点（fail-open）
- [x] T3 `POST /api/settings/beta-apply/check-account`（频率闸、只读、三态）
- [x] T4 `beta_apply_submit` 存在性闸（400 `BETA_APPLY_USERNAME_NOT_FOUND`，不转发/不留痕）
- [x] T5 `BetaApply.vue` 防抖 600ms、not_found 禁用、unknown fail-open、configured 过滤
- [x] T6 zh/en `beta_apply.json` 文案键同步
- [x] T7 新增 `tests/mgmt/test_issue_5297_beta_apply_account_check.py`（20 用例）
- [x] T8 更新 #4481/#4961 回归测试 stub，重生成 openapi 契约副本
- [x] T9 `make lint`、相关 pytest、`scripts/check-arch.py` 通过
- [x] T10 shell 主入口 `openBetaApply` 弹窗补齐同等账号探测/禁用/configured 过滤/错误码映射
- [x] T11 联调验证 gitcode/gitee/github 不存在账号端点确返 404