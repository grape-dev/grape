# Spec: Issue #4758 — worker 仅注入 GRAPE_AUTH_FILE、未注入 GRAPE_SESSION_TOKEN

> Target branch: `dev-zj` | 来源：Issue #4758 Spec v2（issue agent 收口版）

## Objective

worker 启动任务进程时，把已注入的 `GRAPE_AUTH_FILE`（`tk_` 凭据文件）归一导出为
`GRAPE_SESSION_TOKEN`；`grape` CLI 保留 `GRAPE_AUTH_FILE` 文件回退。使 CLI 认证与技能
Prerequisites 的 `${GRAPE_SESSION_TOKEN:+ok}` 口径一致，消除仅注入文件时的 `Missing token`
与「前置检查未通过」误判。

## Scope

### In
- worker 启动脚本（`start-worker.sh` / `scripts/start-worker.sh` / `scripts/start-worker.ps1`；
  以及 `install-worker.sh` 生成的等价启动脚本）凭据归一导出。
- 任务进程环境构造：显式 token 优先、文件回退、文件异常明确报错。
- `grape` CLI 认证解析兼容回退（独立仓 grape-cli，现行版本已实现 `GRAPE_AUTH_FILE` 回退）。
- 技能 Prerequisites 口径对齐（不改 `${GRAPE_SESSION_TOKEN:+ok}` 判定）。
- `grape-cli-reference.md` 凭据通道登记。

### Out
- 凭据签发/吊销（用户管理域）。
- token 续期与过期自愈（#5248）。
- 凭据仓库作用域绑定（#5237）。
- 用户侧配置项与 UI。

## Technical Approach

1. **worker 启动**：`GRAPE_SESSION_TOKEN` 为空且 `GRAPE_AUTH_FILE` 非空时，安全读取文件并
   `export GRAPE_SESSION_TOKEN`；显式非空不动。文件不可读/为空 → 明确报错并 `exit 1`。
2. **任务进程**：`agent._execute_task_impl` 与 executor 两条执行链在 env_extra 合并后调用
   `normalize_session_token_env`，把文件内容归一为 token；任务侧文件异常只记 error 不判死任务
   （严格非零退出由 worker 启动脚本承担）。两者并存且文件值不同时，**仅当该文件是任务自建**
   （任务 cwd 下的常规 `.grape-sess-*.tok`）才刷新为显式 token；worker 启动环境继承的共享
   `GRAPE_AUTH_FILE` 只告警、保持原内容，并从任务 env 移除该通道让显式 token 生效（凭据隔离）。
3. **dsh shell 穿透**：dsh 会 scrub 父环境里匹配 `/KEY|PASSWORD|SECRET|TOKEN/i` 的变量名，
   所以 `prepare_env` 落盘 `GRAPE_AUTH_FILE` 后额外生成 0600 shell shim（`.grape-sess-*.sh`），
   经 `BASH_ENV` 在非交互 bash 启动时从凭据文件重新导出 `GRAPE_SESSION_TOKEN`；随任务凭据
   文件一并清理。`cwd` 为空时 shim 落到凭据文件所在目录（不再因 `makedirs("")` 静默失败）。
4. **CLI 兼容回退（实测顺序）**：`--token` > `GRAPE_AUTH_FILE` > `DSH_GRAPE_SESSION_TOKEN` >
   `GRAPE_SESSION_TOKEN` > `GRAPE_API_TOKEN` > config.json；登记到 `grape-cli-reference.md`。
   五个归一实现（Python / POSIX 启动脚本 / PowerShell / 生成版脚本 / shell shim）统一按「仅 ASCII
   空白（space/tab/CR/LF/VT/FF）视为空白、Unicode 空白（如 NBSP）保留为 token 内容」口径读取文件；
   显式 token 仅含 ASCII 空白时判为未设并回退文件，non-strict 路径移除残留空白 `GRAPE_SESSION_TOKEN`。
5. **安全**：导出链路不回显 token，不写入日志/命令行参数；shim 文件仅含读取指令，不含 token。
   凭据文件刷新/跳过、shim 创建、凭据文件与任务 env 文件清理、任务 env 文件落盘成功路径均写
   结构化审计事件（source/task_id、路径、动作、结果，绝不包含 token 明文/密文）。

## Acceptance Criteria

- [ ] 仅注入 `GRAPE_AUTH_FILE` 的任务进程中，`grape tasks current` / `grape issues detail` 成功。
- [ ] 同进程内 `${GRAPE_SESSION_TOKEN:+ok}` 输出 `ok`。
- [ ] 两者并存时显式 `GRAPE_SESSION_TOKEN` 优先，无认证回归。
- [ ] `GRAPE_AUTH_FILE` 缺失/为空时明确报错并非零退出，不静默降级。
- [ ] 导出链路不回显 token、不落日志/命令行；现有凭据测试通过。
- [ ] 新增「仅文件 / 仅显式 / 两者并存 / 文件异常」四态测试。
