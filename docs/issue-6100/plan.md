# Issue #6100 实现方案

## 1. 令牌派生单一入口

`clone_endpoint.py`

- `clone_username_source(provider, repo_key="", token="")`
  - 非 `basic_password`：常量表，来源 `scheme_const`。
  - `basic_password`：调用 `clone_identity.resolve_login(provider, token)`；
    成功返回 `(login, "token_derived")`；失败抛 `CloneUsernameUnresolved`
    （`CloneEndpointError` 子类，`code=clone_username_unresolved`）。
  - 彻底移除卡 `bot_username` / owner 回退。
- `clone_username(provider, repo_key="", token="")` 返回其用户名。
- `clone_params(repo_key, token="")` 增加 `token` 入参，返回结构新增
  `username_source`；结构不含令牌。
- `_basic_auth` 在 `basic_password` 且未显式给用户名时显式失败，不再猜值。

`clone_identity.py`

- `username_for_token(provider, token, repo_key="")` 委托 `clone_endpoint`：
  非 basic_password → `scheme_const`；basic_password 一律令牌派生，失败抛
  `CloneUsernameUnresolved`。
- 保留缓存/single-flight/失效逻辑不变。

## 2. repogit 单次派生 + 认证归因

- `ensure_repo_base` 调用一次 `username_for_token`，成功日志
  `repo_base clone_username_source=token_derived repo_key=... provider=...`；
  失败以 `clone_username_unresolved` 写入失败现场并返回 None（fail-closed）。
- 已派生的用户名向下透传 `_run_git`，避免二次派生；`_run_git` 当 basic_password
  缺用户名时按同一入口派生（缓存命中），不回落常量。
- `classify_repo_base_error()` 增加认证三档归因；认证失败不写
  `WORKSPACE_WORKTREE_CONFLICT`（`_fail` 记录具体 code，不调用 degrade-refused）。

## 3. 保存期一致性

- `repo_platform_routes.set_platform_bot()`：令牌可解析 login 且人工 username 非空
  且不相等 → `400 CREDENTIAL_USERNAME_MISMATCH`（文案说明该字段仅用于机器人身份）。
- `routes/repos.py` 的两个仓库凭据写端点（`PUT /bot-token`、
  `PUT /{owner}/{repo}/bot-token`）：basic_password 平台无法解析 login → 返回
  `CREDENTIAL_USERNAME_MISMATCH`（附 `repo_key`），把问题前移到托管阶段。
- `credential_errors.py` 补齐 3 个错误码、可行动文案、HTTP 状态映射。

## 4. 其他消费面

- `executor.py` / `takeover.py` / `sandbox_context.py` / `routes/repos.py` 换券：
  改为使用 `clone_params(..., token)` / `username_for_token` 的派生结果；
  沙箱上下文失败标记 `clone_identity_error`，建箱前显式失败，不再静默用卡值。

## 5. 测试

- 更新 `test_clone_identity_dynamic.py`、`test_clone_endpoint_multiplatform.py`、
  `test_new_platform_card_only_onboarding.py` 到新语义。
- 新增 `tests/runtime/test_issue_6100_clone_username_derivation.py`：
  - 个人/组织/他人三种 owner 均 token_derived；
  - 卡上 bot_username 不参与克隆；
  - 不可解析 → clone_username_unresolved；
  - classify_repo_base_error 三档认证 + 超时；
  - `bot_username` 与令牌账号不一致保存拒绝；
  - 报错不回显令牌。