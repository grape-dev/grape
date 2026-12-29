# Plan: Issue #4758

## 改动点

1. 新增 `src/domains/runtime/engine/session_token_env.py`
   - `normalize_session_token_env(env, strict=...)`：显式 token 优先，缺失时读 `GRAPE_AUTH_FILE`。
   - `ensure_auth_file_shell_shim(env, cwd)`：生成 0600 `.grape-sess-*.sh`，经 `BASH_ENV`
     在 shell 启动时重新导出 token；不覆盖他人 `BASH_ENV`。
2. `src/domains/runtime/engine/agent.py`：任务 env 解密/刷新后归一 token。
3. `src/domains/runtime/agents/executor.py`：ACP 与通用两条流式执行链在 env_extra 合并后归一；
   `prepare_env` 成功后安装 shell shim；收尾清理 auth 文件、shim 与陈旧 shim。
4. 启动脚本：
   - `scripts/start-worker.sh`、`scripts/start-worker.ps1` 在 daemon 分支前归一导出
     （runtime.env 先按三口径加载），文件异常非零退出。dev 已合并根目录启动器，不再维护
     单独 `start-worker.sh` 副本。
   - `scripts/install-worker.sh` 内嵌生成脚本同步（非 systemd 安装分支）；生成版只在
     凭据归一之前单次 source runtime.env（避免空 token 行覆盖归一值）。
   - systemd 安装形态（`ExecStart` 直跑 `python -m src.domains.runtime.engine.agent` +
     `EnvironmentFile`，不生成/不执行 start-worker.sh）由 `agent.main()` 入口调用
     `boot_normalize_session_token_env(os.environ)` 完成同口径启动级归一与严检
     （仅文件 → 导出 token；文件缺失/为空 → 明确报错并以 78 退出），不改 unit 模板
     为 `ExecStartPre`（无法向 ExecStart 导出 env）。
5. 文档：`docs/issue-4758/*`、`grape-cli-reference.md` 凭据通道登记。

## 测试

`tests/runtime/test_issue_4758_session_token_env.py`
- 单元：仅文件 / 仅显式 / 两者并存 / 缺失 / 为空 / 无通道 / strict 与非 strict。
- shell shim：真实启用 `BASH_ENV` 的 bash 子进程验证 `${GRAPE_SESSION_TOKEN:+ok}`。
- 启动脚本行为：临时 `$HOME/.grape/runtime.env` + 假 Python，验证文件归一、显式优先、
  文件缺失/为空非零退出；断言输出不含 token 明文。
- 源码守卫：Windows 启动脚本与 install-worker 生成脚本包含归一逻辑。

回归：`test_dsh_runtime.py`、`test_issue_3424_task_env_file.py`、`test_executor_token_env.py`、
`test_issue_5370_codearts_wrapper_provision.py`、`test_legacy_entrypoint_compat.py`。

## 第三轮整改（PR #3256 架构守护 3.0，12-23）

- **F1/A9 凭据隔离**：`normalize_session_token_env(..., cwd=...)` 只把任务自建（任务 cwd 下
  常规 `.grape-sess-*.tok`，拒绝 symlink）的 `GRAPE_AUTH_FILE` 刷新为显式 token；worker 注入的
  共享凭据文件只告警、保持原内容，并从任务 env 移除 `GRAPE_AUTH_FILE` 使显式 token 生效。
  `agent.py` / executor 两条执行链均传入任务 `cwd` 与 `task_id`。补共享文件不被覆写、跨 cwd
  同名文件不被覆写、并发任务不串写等回归用例。
- **F3/C3 结构化审计**：新增 `audit_credential_file_event`（`credential_file_audit` JSON，
  含 source/task_id/path/action/result，不含 token 明文/密文），覆盖凭据文件刷新成功/跳过/
  失败、shim 创建、凭据/shim/任务 env 清理、任务 env 文件落盘成功路径。
- **CS4-21 临时文件清理**：`_sync_auth_file_to_explicit` 在 `finally` 清理 `.sync` 副本，
  失败路径不再残留；补 `os.replace` 失败用例。
- **CS2-01 前缀复用**：`_hook_bash_env` 改用 `task_env_file.ENV_FILE_PREFIX`。
- **范围收敛**：分支 rebase 到 gitcode `dev` 尖端，仅保留 3 个 #4758 提交；#5371 的
  `probe_dispatch` 300s 预算与 #3424 的 `task_env_file` 均已在 dev 基线（F2 不再由本 PR
  引入，数值待多引擎冷启动 p95 实测另单决策）。

## 复审整改（PR #3256 QA 第二轮）

- **F1 凭据优先级**：实测 deployed `grape_cli.config::effective_token_channel` 为
  `--token` > `GRAPE_AUTH_FILE` > `DSH_GRAPE_SESSION_TOKEN` > `GRAPE_SESSION_TOKEN` >
  `GRAPE_API_TOKEN` > config.json（文件通道高于环境变量）。5 份 `grape-cli-reference.md`
  按实测顺序校正；`normalize_session_token_env` 在显式 token 与陈旧文件并存时把文件刷新为
  显式 token，使 AC「显式优先」在 CLI 文件优先通道与 dsh shim 上也成立。新增
  `test_cli_file_channel_resolves_explicit_token_after_sync`（真实 CLI 通道断言，
  grape_cli 未安装时 skip）。
- **F2 空 cwd**：`_write_shim` 先算目标路径再 `makedirs(dirname)`，空 cwd 回退到凭据文件
  同目录；补 `test_empty_cwd_writes_shim_next_to_auth_file`。
- **F3 五实现口径**：Python / repo POSIX 启动脚本 / 生成版 / shim / PowerShell 统一为
  「仅 ASCII 空白（space/tab/CR/LF/VT/FF）视为空白，Unicode 空白（如 NBSP）不视为空白、
  保留为显式 token」；对应 `strip(_ASCII_WHITESPACE)`、ASCII 空白过滤、
  `LC_ALL=C tr -d '[:space:]'`、`-replace '[ \t\r\n\v\f]',''`，补跨实现一致性用例。
- **F5 CI 注册**：`tests/runtime/test_issue_4758_session_token_env.py` 登记到
  `.github/workflows/lint.yml` 的显式 pytest 清单。
- **F6 启动矩阵**：新增 `test_worker_start_credential_matrix`，覆盖脚本形态
  （install-worker 生成版/root-systemd 与 repo 版/user-nohup）× 生命周期
  （全新 / 升级重启 / 配置变更重启）6 格；`test_credential_block_precedes_identity_branch`
  断言凭据归一先于 daemon/身份分支，证明身份维度的等价性。真实 sudo/systemd 安装无法在
  单测内复现，需在受控主机上补一轮人工安装验证（本 PR 不覆盖）；该路径的启动级归一/严检
  现由 `agent.main()` 入口的 `boot_normalize_session_token_env` 覆盖（见下节 D1）。

## 真机 E2E 整改（PR #3256 tb-20261229-0100，D1-D3）

- **D1 启动级覆盖 systemd 路径**：`session_token_env.boot_normalize_session_token_env(env)`
  包装 `normalize_session_token_env(env, strict=True, source="agent boot")`；`agent.main()`
  在 `RUNTIME_TOKEN` 检查之后、联网/干活之前调用它（`os.environ`）。文件缺失/不可读/为空
  时写 error 日志 + stderr 报错（不回显 token）并以退出码 78（CONFIG）退出。systemd
  `ExecStart` 直跑 agent 模块也获得与 start-worker 脚本同口径的启动归一与严检；unit
  模板不放 `ExecStartPre`（无法导出 env 给 `ExecStart`）。测试三态：仅文件导出、
  显式 token 优先、缺失/为空 exit 78，另加 main 调用顺序源级断言。
- **D2 刷新失败移除陈旧文件通道**：显式 token + 任务自有 `.tok` 且
  `_sync_auth_file_to_explicit` 返回 False 时，`env.pop(AUTH_FILE_ENV, None)` + 失败审计
  （detail 注明已移除文件通道）+ warning 日志（与 F1 共享文件同口径只留显式 token）。
  回归用例覆盖：`os.replace` 注入失败后 `AUTH_FILE_ENV` 不在 env、`GRAPE_SESSION_TOKEN`
  仍为显式值，二次 normalize 不复活旧 token。
- **D3 生成版脚本单次 source**：`scripts/install-worker.sh` 生成版 start-worker.sh 删除
  旧块二次 `set -a; . "$ENV_FILE"; set +a`（保留凭据归一之前头部唯一一次 source），
  与 repo 版一致。回归断言抽取生成 heredoc，`set -a; . "$ENV_FILE"` 计数 = 1 且位于
  凭据归一之前。

## 真机 E2E 整改 R2（PR #3256 tb-20261229-0200，D2-R1 / D1-R1）

- **D2-R1 刷新失败一并清文件通道**：`_refresh_session_token_before_execution` 刷新无果时
  除清 `GRAPE_SESSION_TOKEN` 外一并 `env.pop("GRAPE_AUTH_FILE")`；file-only 与显式 token +
  任务自有同值文件两条路径都补参数化回归用例
  `test_preflight_refresh_failure_clears_file_channel_and_does_not_resurrect`，二次
  `normalize_session_token_env` 不再从残留文件复活陈旧 token。
- **D1-R1 boot 路径边界与启动脚本对齐**：`boot_normalize_session_token_env` 在显式
  `GRAPE_SESSION_TOKEN` 已存在时直接返回——不进入空 cwd 的任务自有文件判定、不改写凭据
  文件、不移除 `GRAPE_AUTH_FILE`，与 `start-worker.sh` / `start-worker.ps1`「显式 token
  存在不进归一」同口径；补回归用例
  `test_boot_normalize_keeps_explicit_token_and_shared_auth_file`。

## D14 gate 整改（PR #3256 QA 设备域轨，12-29）

- **F1 空白显式 token 边界统一（仅 ASCII 空白）**：显式 `GRAPE_SESSION_TOKEN` 仅含
  ASCII 空白（space/tab/CR/LF/VT/FF）视为未设，回退 `GRAPE_AUTH_FILE`；Unicode 空白
  （如 NBSP U+00A0）不视为空白、五份实现一致保留为显式 token。文件缺失/为空时各实现
  统一失败。同步修 repo POSIX `scripts/start-worker.sh`、`scripts/start-worker.ps1`
  （`-replace '[ \t\r\n\v\f]',''` 判空）、`scripts/install-worker.sh` 生成版 heredoc 与
  shell shim 为 locale 无关的 ASCII 口径（`LC_ALL=C tr -d '[:space:]'`）；Python 判空
  `.strip(_ASCII_WHITESPACE)`、读文件只去 ASCII 空白。逐实现边界用例：
  `test_whitespace_only_explicit_token_falls_back_to_file_across_implementations`、
  `test_whitespace_only_explicit_token_missing_or_empty_file_fails_across_implementations`、
  `test_nbsp_explicit_token_not_treated_as_whitespace_across_implementations` 等。
- **non-strict 清理空白显式值**：空白显式 token 在回退前从 env 移除并写结构化审计/
  warning（不泄 token）；文件缺失/不可读/为空时 non-strict 不留下「已设但空白」的
  `GRAPE_SESSION_TOKEN`（`${TOKEN:+ok}` 为假），shim/启动脚本同样先 `unset`；strict
  路径保持明确报错/非零退出。
