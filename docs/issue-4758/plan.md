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
