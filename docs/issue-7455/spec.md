# Issue #7455 Spec：Agent 环境停转长期 VCS token（C6 灰度三态）

## 目标
Agent 执行环境不再出现平台长期 VCS 凭据；`_build_acp_envs` 按
`GRAPE_VCS_TOKEN_MODE=legacy|dual|short`（默认 `legacy`）控制长期凭据转发。
`short` 模式下沙箱内 git 操作走既有 `grape git` + `GRAPE_SESSION_TOKEN` /
`GRAPE_AUTH_FILE` 通道，服务端签发短时 `gcred_` 凭据（TTL 600s，上限 900s，
任务结束立即失效，不可续期）。

## R1 消费方审计（简化口径）
| 消费面 | 实际读取 | 归类 |
|--------|----------|------|
| askpass 回调 | 云端预克隆显式注入 `GIT_BOT_TOKEN`/`GIT_BOT_USERNAME` 到单条命令 env；askpass 脚本不读取 `BOT_*_TOKEN` | 可去除（不消费 env 命中键） |
| 沙箱内直接 `git clone/push` | 平台预克隆由 prepare 阶段显式传参完成；agent 侧直接 git 无 askpass env | 可走 CLI 转发 |
| `grape CLI` 子进程 | 携带 `GRAPE_SESSION_TOKEN`（env 或 0600 `GRAPE_AUTH_FILE`）调用服务端 `/git-credential` / `/git-proxy` | 可走 CLI 转发（必须保留通道） |
| 其他工具 `env` 读取 | `BOT_<P>_TOKEN` / `USER_<P>_TOKEN` / `BOT_TOKEN` 原值直接可见 | 可去除（即本次泄露面） |

结论：全部合法消费面均可走既有 CLI 会话通道，R2/R3 采用简化口径：停转 env 转发
+ 保持 CLI 会话/短时凭据通道覆盖；不新增 env 内长期凭据消费方。

## R2 短时凭据
复用既有 `session_api_tokens` 表与 `gcred_` 券机制：
- 绑定：`session_key=gitcredential:<task_id>:<random>`（task 绑定）、`repo_key`、
  `kind=git_credential`（用途=VCS）；
- TTL：默认 600s，强制上限 900s（`GIT_CREDENTIAL_MAX_TTL`）；
- 生命周期：任务终态 `revoke_session_token(task_id)` 立即把券过期；不在
  `extend_session_token` 的精确 key 续期范围内（不可续期）；
- 失效：过期/未知/伪造券 → 401 `GIT_CREDENTIAL_EXPIRED` / `GIT_CREDENTIAL_INVALID`；
  跨仓库 → 403 `GIT_CREDENTIAL_REPO_MISMATCH`；
- 通道：CLI 持 `GRAPE_SESSION_TOKEN` / `GRAPE_AUTH_FILE`（0600）换取短时券或平台
  凭据，不新增明文落盘。

## R3/R4/R5
- `_build_acp_envs` 在 `short` 模式丢弃所有 `is_long_lived_vcs_token_env` 命中键；`legacy` 保持
  现状；`dual` 双注（长期 + 会话通道）；非法/空值按 `legacy` 并 WARNING 一次。
- 新增 `grape_vcs_token_auth_failures_total{channel,status}`，通道枚举
  `cli_session` / `askpass_short` / `legacy_env`。
- 测试：三态行为、签发/过期/任务结束/不可续期/401/403、指标通道区分。

## 边界
不改 compose/entrypoint、不动 redact/payload_guard/autopilot 授权，不新增明文落盘。
