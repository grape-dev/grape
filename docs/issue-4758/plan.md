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
   - `scripts/start-worker.sh`、`start-worker.sh`、`scripts/start-worker.ps1` 在 daemon 分支前
     归一导出，文件异常非零退出。
   - `scripts/install-worker.sh` 内嵌生成脚本同步（生产 root/systemd 路径）。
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
- **F3 四实现口径**：Python / POSIX 启动脚本 / shim / PowerShell 统一为「去除全部空白字符」
  （`"".join(split())`、`tr -d '[:space:]'`、`-replace '\s',''`），补跨实现一致性用例。
- **F5 CI 注册**：`tests/runtime/test_issue_4758_session_token_env.py` 登记到
  `.github/workflows/lint.yml` 的显式 pytest 清单。
- **F6 启动矩阵**：新增 `test_worker_start_credential_matrix`，覆盖脚本形态
  （install-worker 生成版/root-systemd 与 repo 版/user-nohup）× 生命周期
  （全新 / 升级重启 / 配置变更重启）6 格；`test_credential_block_precedes_identity_branch`
  断言凭据归一先于 daemon/身份分支，证明身份维度的等价性。真实 sudo/systemd 安装无法在
  单测内复现，需在受控主机上补一轮人工安装验证（本 PR 不覆盖）。
