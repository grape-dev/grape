# Plan: Issue #7772

## 根因
1. 服务端 `/api/runtime/tasks/{id}/env` 同步会话令牌时存在失败静默降级：同步失败仍返回 2xx，旧令牌可能留在 `env_extra_plain`，且启动前未按续签窗口刷新。
2. 运行时 ACP 环境构造 (`_stream_acp`) 在 `GRAPE_SESSION_TOKEN` 缺失或认证通道未就绪时仍继续拉起 ACP 子进程，agent 运行中以 401 长时间轮询。
3. `env_visibility` 快照对 env 通道令牌缺失仅输出 unknown 并写 debug 日志，未输出明确告警。

## 改动
1. `src/domains/runtime/engine/acp_bootstrap.py`
   - 新增 `preflight_acp_session_token` 与 `session_token_preflight_required`：检查令牌非空、`tk_` 前缀及可选的有效性校验，返回明确错误码与原因。
2. `src/domains/runtime/agents/executor.py`
   - 令牌格式判据收敛到 `acp_bootstrap.session_token_format_ok`（前缀常量复用内核 `SESSION_TOKEN_PREFIX`），`_check_auth_env_contract`/`_publish_auth_ready`/预检共用同一判官；启动门禁与 direct 统一走 `preflight_acp_session_token`，direct 在本地凭据库可用时附带 `verify_session_token`，独立 worker 不做查表校验（有效期由服务端 `/env` 同步保证）。
   - `_stream_acp` 与 `_stream_agent_impl` 在启动引擎前执行令牌预检与认证通道就绪门禁；有任务上下文的会话失败时输出明确 `done` 错误而不启动子进程。
   - 清理从父进程继承的 ambient 凭据键，仅使用任务级 `env_extra` 注入值。
   - `_check_auth_env_contract` 支持 `required` 标记，令牌缺失时输出 `warning`/`missing` 字段与 WARNING 日志，`channel_ok`/`ready` 仍按实际注入结果计算。
   - `_persist_env_visibility` 保留 `warning`/`missing` 字段。
3. `src/domains/runtime/engine/service.py`
   - 新增 `SESSION_TOKEN_PREFLIGHT_FAILED` 诊断与 `prepare_task_session_token_for_env`，按续签窗口同步并回写任务快照；失败时清空返回 env 中的失效令牌并落诊断。
4. `src/domains/runtime/routes/runtime.py`
   - `/tasks/{id}/env` 改用统一刷新 helper，并将 `env_extra_plain` 中的令牌与本次同步结果对齐；快速路径保留 `warning` 字段。
5. `src/domains/runtime/engine/agent.py`
   - worker 在启动会话前发现令牌预检失败时重新拉取 `/env` 有限次刷新并同步任务环境快照，仍失败交由 `_stream_acp` 门禁快速失败。
6. `src/domains/runtime/engine/direct_executor.py`
   - direct 执行在令牌注入诊断非空时有限重试并清除失效值，最终由 ACP 启动预检快速失败。
7. `tests/runtime/test_issue_7772_session_token_preflight.py`
   - 覆盖令牌预检、ACP 启动门禁、快照告警字段、`/env` 令牌同源同步与失败清理。
   - 数值来源与待测项记录于 `docs/issue-7772/numeric-basis.md` 与 `docs/issue-7772/pending-values.md`。
