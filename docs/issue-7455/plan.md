# Issue #7455 方案设计

## 1. 模式开关
新增 `src/kernel/vcs_token_mode.py`：解析 `GRAPE_VCS_TOKEN_MODE`（`legacy|dual|short`，
默认 `legacy`），非法/空值回落 `legacy` 并按非法值去重 WARNING 一次。

## 2. ACP env 注入
`src/domains/runtime/agents/executor.py::_build_acp_envs` 的 `is_vcs_token_env`
转发块仅在模式非 `short` 时执行；`legacy`/`dual` 保持长期 token 转发，`short`
出口按 `is_long_lived_vcs_token_env`（覆盖 `GIT_BOT_TOKEN`）剔除全部长期 VCS
token，云沙箱出口共用同一谓词。`GRAPE_SESSION_TOKEN`、`GRAPE_AUTH_FILE` 等既有上下文/
认证通道保持透传。

## 3. 短时凭据约束与观测
- `src/domains/mgmt/git_credential_grant.py`：`GIT_CREDENTIAL_MAX_TTL=900`，签发时
  夹取 TTL；`inspect` 补充 `task_session_key` 辨识字段。
- `src/kernel/vcs_token_metrics.py`：新增
  `grape_vcs_token_auth_failures_total{channel,status}`（通道
  `cli_session|askpass_short|legacy_env`，状态 `401|403`），注册进 observability
  registry。
- 接线：`git_proxy.py`（会话/短时券/上游 401/403）、`repos.py`（git-credential
  换券 401）、`repogit.py`（长期平台凭据 git 操作 401/403 回流）。
- 回归：`tests/runtime/test_issue_7455_vcs_token_mode.py`、
  `tests/kernel/test_issue_7455_vcs_token_metrics.py`、
  `tests/api/test_issue_7455_vcs_short_token.py`。
