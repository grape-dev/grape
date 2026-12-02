# Issue #5297 Plan — 内测申请账号真实性校验

## 设计决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 校验位置 | 前端 + 服务端双层 | 前端保 UX；匿名公开端点必可被直调，服务端闸兜底 |
| 探测能力 | 渠道卡 `existence_url` 单一真源 | 与 #5219 同源；加渠道/换端点不改代码 |
| huawei | fail-open（`unknown`） | 无匿名存在性端点，禁用会阻断全部华为用户 |
| 失败口径 | 仅 404/410/200+NOT_EXIST 判不存在 | 429/超时/5xx 不误伤真实用户 |
| gitee 组织名 | 额外声明 `org_existence_url`（`/orgs/{login}`） | `/users/{login}` 对组织返回 404；补探避免误判组织账号 |
| 探测频率 | 复用 `_submit_guard`，独立 `check-ip:` IP 桶 + `check:` 账户桶 | 防匿名刷第三方 API，且与正式提交 `ip:`/`acct:` 桶隔离、不消耗提交配额 |

## 落地顺序
1. `providers.py`：`existence_url`/`org_existence_url` 合法键 + `check_login_exists()`；D109 表驱动时回落文件卡。
2. `configs/oauth-providers.json`：gitcode/github/gitee 声明 `existence_url`；gitee 另声明 `org_existence_url`；huawei 不声明。
3. `settings.py`：`BetaApplyCheckAccountBody` + `check-account` 端点；submit 存在性闸。
4. `BetaApply.vue`：防抖探测、按钮禁用、unknown 提示、configured 过滤、错误码映射。
4b. `shell/js/app.js` 主入口 `openBetaApply` 弹窗：与 Vue 同等防抖探测、not_found 禁用/提示、configured 过滤、`BETA_APPLY_USERNAME_NOT_FOUND` 映射。
5. `locales/{zh,en}/beta_apply.json`：新增文案键并保持键集一致。
6. `beta_apply_metrics.py`：新增 `username_not_found` 有界标签。
7. 重生成 `src/api/frontend/shell/openapi.json`。

## 测试策略
- 单元：`check_login_exists` 三分支 + 404/410/200+NOT_EXIST/429/超时/无端点/URL 编码。
- 路由：`check-account` 三态 + 频率闸；submit not_found 不转发/不留痕，found/unknown 放行。
- 静态守卫：Vue 与 shell 弹窗的防抖/禁用/configured 过滤/错误码映射；zh/en 键集一致；渠道卡端点。
- 联调：真实调用 gitcode/gitee/github 不存在账号端点确返 404（gitcode 另回 `NOT_EXIST` 标记）。
- 回归：`test_issue_4481`、`test_issue_4961` 的提交用例统一 stub 探测为 unknown。