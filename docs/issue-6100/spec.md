# Issue #6100 规格：Gitee 克隆用户名按令牌派生

## 问题

`clone_auth=basic_password`（Gitee）克隆把 HTTP Basic 用户名取自平台卡
`bot_username`，而密码是本次克隆实际使用的令牌。当卡上用户名与令牌所属账号不是
同一账号时，上游必然返回 `The token username invalid` / 403，且错误被归为网络类，
可能同时出现 `WORKSPACE_WORKTREE_CONFLICT`，排障方向被误导。

## 根因

1. `clone_endpoint.clone_username_source()` 的 `basic_password` 分支持续读卡值 /
   仓库 owner，`clone_params()` 不接收令牌，用户名与令牌天然不同源。
2. `clone_identity.username_for_token()` 解析失败后回落卡值/owner，且来源档是
   `token_owner`，不是可验收的 `token_derived`。
3. `repogit.repo_base` 对回落档位只打 WARNING 后继续发 git。
4. `classify_repo_base_error()` 只区分超时/网络，认证 403 被归为 `GIT_FETCH_NETWORK`。
5. 保存期：平台卡 `set_platform_bot()` 对用户名与令牌账号不一致只 WARNING；
   托管仓库绑定点对不可派生凭据未显式拒绝。

## 目标语义

- `basic_password` 的克隆用户名**只能由本次令牌派生**；来源固定 `token_derived`。
- 派生失败（空令牌 / 上游拒绝 / 无 login）抛显式 `clone_username_unresolved`，
  **不回退卡值/owner**，不发起带猜测用户名的 git。
- `bot_username` 退出克隆语义，仅保留机器人身份（self-loop / 协作者邀请）。
- 非 `basic_password` 平台（gitcode/github/gitlab）保持常量用户名，零行为变化。
- 基线认证失败错误码分层：
  - stderr 命中 `token username invalid` → `CREDENTIAL_USERNAME_MISMATCH`
  - 401 → `CREDENTIAL_TOKEN_REJECTED_UPSTREAM`
  - 403（非用户名字段）→ `CREDENTIAL_PERMISSION_DENIED`
  - 认证失败不得附带 `WORKSPACE_WORKTREE_CONFLICT`
- 报错包含 `repo_key` / `provider` / 用户名来源，绝不回显令牌。

## 裁定（本分支新增，避免语义漂移）

1. **保存期一致性拦截只对 `clone_auth=basic_password` 生效**。其它平台该字段只表示
   机器人身份（self-loop / 协作者邀请），`bot_username` 与令牌账号不同是**合法别名**
   （原代码注释：`保留人工值（可能是刻意的别名）`），因此只 WARNING 不拒绝保存——
   否则保存一张卡上任何字段都会因别名被打回。
2. **可用性取舍：`basic_password` 的 clone 可用性从此依赖平台 API**。
   用户名必须由令牌派生（`GET /user`，进程内 1h 缓存），这是正确性换可用性的显式取舍：
   令牌无 `/user` 权限（项目/部署令牌）、平台 API 限流或不可达时，克隆 fail-closed
   （`clone_username_unresolved`），不再用猜出来的用户名去换「偶尔能成」。
   代价与出口写进错误文案：换有权调用 `/user` 的令牌，或把该仓库改用机器人令牌。
3. **失败必须在任务侧带稳定码**：沙箱路径此前在 prepare 线程抛裸 `RuntimeError`，
   上层只能记成通用 runtime 文本（归因再次失真）。现改为建箱前 fail-closed，
   返回 `_error_code=credential_username_mismatch` 并进观测白名单。

## 验收

1. 个人仓 / 组织仓 / 他人仓三种归属克隆均不出现 `The token username invalid`；
   日志可见 `clone_username_source=token_derived`。
2. `basic_password` 平台的卡上 `bot_username` 改成另一账号名 → 平台卡保存返回
   `CREDENTIAL_USERNAME_MISMATCH`；**其它平台同样的别名保存成功**（只留痕）。
3. 无该仓库权限的令牌 → `CREDENTIAL_PERMISSION_DENIED`，不是 worktree 冲突。
4. 令牌不可解析 → `clone_username_unresolved` 显式错误，不发起猜测用户名 git；
   沙箱路径同样在建箱前失败，且任务侧带 `credential_username_mismatch` 码。
5. 非 `basic_password` 平台行为不变。