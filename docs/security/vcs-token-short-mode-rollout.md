# C6 能力面收口：VCS token 三态灰度上线流程

> Issue #7455（2026-12-18）| 目标分支 `dev`

## 1. R1 消费方审计结论

对 `is_vcs_token_env` 命中键（`BOT_<P>_TOKEN` / `USER_<P>_TOKEN` / `BOT_TOKEN`）在
沙箱/agent 侧消费面逐一核对：

| 消费面 | 现状读取路径 | 归类 |
|--------|--------------|------|
| askpass 回调 | DevBox/CubeSandbox 预克隆脚本通过单条命令 env 显式传 `GIT_BOT_TOKEN` / `GIT_BOT_USERNAME`；脚本不读 `BOT_*_TOKEN`。`GIT_ASKPASS` 枚举仅保留路径透传 | 可去除（不消费命中键） |
| 沙箱内直接 `git clone/push` | 平台预克隆/刷新由 prepare 阶段显式传参完成；agent 侧直接 git 无 askpass 凭据 env | 可走 CLI 转发 |
| `grape CLI` 子进程 | `grape git / git-repo / issues` 以 `GRAPE_SESSION_TOKEN`（或 0600 `GRAPE_AUTH_FILE`）调用服务端；git 凭据由 `/api/repos/.../git-credential` 现取 | 可走 CLI 转发（必须保留） |
| 其他工具 `env` 读取 | 此前 ACP 子进程 env 中 `BOT_*` / `USER_*` 原值直接可见 | 可去除（即 C6 泄露面） |

判定：全部合法消费面均可走既有 CLI + `GRAPE_SESSION_TOKEN` / `GRAPE_AUTH_FILE`
通道，R2/R3 采用简化口径——**停转 `_build_acp_envs` 长期 token 转发 + 保留/补强
CLI 会话通道**，不新增 env 内长期凭据消费方。

## 2. 沙箱内 git 凭据新链路（short 模式）

1. Agent 执行 `grape git push/fetch/clone`（或 `grape git-repo`），进程携带
   `GRAPE_SESSION_TOKEN`（scrub 引擎经 0600 `.grape-sess-*.tok` 文件由
   `GRAPE_AUTH_FILE` 读取）。
2. 服务端 `/api/repos/{owner}/{repo}/git-credential` 以会话 token 鉴权后换取凭据；
   短时通道使用 `gcred_` 券：`session_key=gitcredential:<task_id>:<random>`（绑定
   task）、`repo_key`（绑定仓库）、`kind=git_credential`（用途=VCS）。
3. 短时券默认 TTL 600s、强制上限 900s（≤15 分钟）；任务终态由
   `revoke_session_token(task_id)` 立即作废；不在 `extend_session_token` 精确 key
   续期范围内（不可续期）。不新增明文落盘。
4. 代理 `/api/git-proxy` 校验券：过期/伪造 → 401
   `GIT_CREDENTIAL_EXPIRED` / `GIT_CREDENTIAL_INVALID`；跨仓 → 403
   `GIT_CREDENTIAL_REPO_MISMATCH`；会话 token 失效/越权 → 401/403（`cli_session`）。
5. 平台预克隆的 askpass 仍只在单条命令 env 中短暂持有 `GIT_BOT_TOKEN`，不进入
   常驻 agent 环境。

## 3. 灰度开关

环境变量 `GRAPE_VCS_TOKEN_MODE=legacy|dual|short`（默认 `legacy`；非法/空值按
`legacy` 处理并 WARNING 一次）：

| 模式 | `_build_acp_envs` 行为 |
|------|--------------------------|
| `legacy` | 现状：转发 `BOT_*` / `USER_*` / `BOT_TOKEN` + 会话通道 |
| `dual` | 观察期：长期 token 与会话/短时通道同时保留，按通道计数对比 |
| `short` | 停转所有 `is_long_lived_vcs_token_env` 键（含 `GIT_BOT_TOKEN`），仅保留 CLI 会话/短时凭据通道 |

## 4. 上线流程（legacy → dual → short）

1. **基线（legacy）**：保持默认值部署，记录 24h 计数，以及同等 Git 操作量。
   `legacy_env` 由 worker 直连上游 git 时记录，worker 无 /metrics 端点（其进程内
   prometheus 计数为 no-op），该通道基线取心跳落库后由控制面导出的节点序列
   `grape_node_vcs_legacy_auth_failures_total{host,status}`（按 host 求和即全局 401/403）；
   `cli_session` / `askpass_short` 在控制面 git 代理记录，取
   `grape_vcs_token_auth_failures_total{channel,status}`。
2. **观察期（dual）**：设置 `GRAPE_VCS_TOKEN_MODE=dual` 并重启 worker。至少观察
   24h 且累计 ≥100 次 Git 操作（不足则延长观察期）。判定阈值（初始建议，按观察
   期流量校准）：
   - 进入条件：`cli_session` 与 `askpass_short` 的 401/403 比例相对 legacy 基线
     增幅 ≤0，且无持续认证失败；`legacy_env` 失败计数仅作为旧通道归因参照。
   - 若 `cli_session` 401/403 比例上升 >5% 或出现成片认证失败：保持 dual，定位
     通道后修复，不推进 short。

   > **阈值来源登记（Issue #7455，闸二 B2 条件项）**：本节的 `24h`、`≥100 次 Git
   > 操作`、`>5%` 三个数值为**待决策占位符**——dual 观察期尚未运行，无生产实测可
   > 回填。语义：观察窗下限（时长与样本量各设一道，避免小样本误判）与回归容忍
   > 上限。处置口径：首个 dual 观察期结束后按实测回填（或由维护者按流量规模
   > 显式定值），回填时删除本登记；在此之前不得视为已验证的规范值。
3. **切换（short）**：设置 `GRAPE_VCS_TOKEN_MODE=short` 并重启 worker。验收：
   - `_build_acp_envs` 输出无任何 `^(?:BOT|USER)_(?:[A-Z0-9]+_)*TOKEN$` 键；
   - `cli_session` / `askpass_short` 的 401/403 比例与 dual 观察期持平或下降；
   - 任务内 `grape git push/clone` 成功率无回归。

## 5. 回退步骤

- 立即回退：将 `GRAPE_VCS_TOKEN_MODE` 改回 `dual`（或 `legacy`）并重启 worker；
  无需改代码/数据，默认 legacy 行为与改造前一致。
- 短时券异常：可将 `GRAPE_VCS_TOKEN_MODE` 回退 `legacy`，或依赖券自身 TTL（≤900s）
  与任务终态吊销自动失效；已签发短时券无需手工清理。
- 回退后复核 `grape_vcs_token_auth_failures_total` 各通道 401/403 是否回落。

## 6. 指标口径

`grape_vcs_token_auth_failures_total{channel,status}`：
- `channel=cli_session`：会话 token 在 git 代理/换券/代理上游 401/403；
- `channel=askpass_short`：短时 `gcred_` 券过期/无效/跨仓/代理上游 401/403；
- `channel=legacy_env`：长期平台凭据 git 操作 401/403 回流。
标签只有固定枚举（未知归 `other`），不含 token、repo、task 等高基数值。

worker 侧的 `legacy_env` 计数是 worker 进程内的累计值，进程重启即清零并由下一次
心跳重新上报；经心跳落库后由控制面导出为节点序列
`grape_node_vcs_legacy_auth_failures_total{host,status}`（`status=401|403`，按 host
求和即全局值）；worker 无 /metrics，进程内 `grape_vcs_token_auth_failures_total` 在
worker 上是 no-op，故该通道不得只看控制面进程的 counter，比较基线时须以重启后的
上报序列为准。
