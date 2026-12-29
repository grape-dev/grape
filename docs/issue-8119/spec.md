# Spec: Issue #8119 — runtime env contract GRAPE_ISSUE_ID resolve failed 诊断与 worker 运行包补齐

## Objective

修复 worker 侧 runtime env contract 解析 `GRAPE_ISSUE_ID` 时因运行包缺少 `src.api.event_rule` 导致 `ModuleNotFoundError` 被静默降级的问题，并让 resolve failed 日志可按 `task_id` 与 `backend` 检索。

## Scope

### In Scope

- `src/kernel/worker_package.py`：将 `src/api/event_rule.py` 加入 worker 运行包 `MANIFEST`，并把 `src.api.event_rule` 与 `src.domains.runtime.pipeline.event_pipeline` 纳入 `WORKER_REQUIRED_IMPORTS` 覆盖守卫。
- `src/domains/runtime/agents/executor.py`：`_apply_runtime_env_contract` 捕获解析失败时输出显式诊断（`missing_module` 与 `available_api_modules` 或异常原因），并在日志行写入 `[task <task_id>]`、`seq` 与 `backend`。
- `src/domains/runtime/pipeline/event_pipeline.py`：`emit_issue_id_env` 的 resolve failed 日志行同样携带 `[task <task_id>]`。
- 新增回归测试覆盖运行包覆盖守卫与日志诊断/检索标记。

### Out of Scope

- 不修改 `GRAPE_ISSUE_ID` 解析语义与 `ISSUE_NUMBER` 回退口径。
- 不修改 `obs logs` 查询接口与日志转发协议。

## Technical Approach

1. 补齐 worker 运行包 `MANIFEST` 的 `src/api/event_rule.py`，使 `event_pipeline` 顶层导入在 worker 侧可用；通过 `WORKER_REQUIRED_IMPORTS` 守卫阻止再次漏打包。
2. 解析器捕获 `ImportError` 时补充可诊断信息：`missing_module=<模块名>` 与 `available_api_modules=<src.api 下可用模块列表>`；普通异常保留类型与原因。
3. 日志行携带 `[task t_xxxxxxxx]` 标记，与 `src.domains.insight.observability.logs.extract_context` 的 task_id 提取约定一致，`obs logs --task_id` 可按任务检索；同时保留 `backend=` 与 `seq=`。

## Acceptance

- [ ] worker 运行包包含 `src/api/event_rule.py`，覆盖守卫在缺失时抛出 `RuntimeError`。
- [ ] `GRAPE_ISSUE_ID` resolve 失败时输出含 `task_id`、`backend`、`missing_module` 与可用模块列表的 WARNING 日志。
- [ ] 日志行中的 `[task t_...]` 能被 `obs_log` 的 `extract_context` 提取为 task_id。

## Priority

P3
