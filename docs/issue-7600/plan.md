# Issue #7600 实现方案 — 会话 pnpm store 只读

需求与验收以 Issue 内 Spec 为准（`spec-ready`，不重造）。本文只记录落点、关键决策与实测证据。

## 落点

| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/workspace_cache_env.py` | 新增 `inject_pnpm_store_env` / `probe_pnpm_store` / `resolve_pnpm_store_path`（与 Maven 的 `inject_maven_workspace_env` 同一 seam） |
| `src/domains/runtime/agents/executor.py` | `_apply_runtime_env_contract` 调用 `_apply_pnpm_store_env_contract`：setdefault 注入 + 启动探活 + 结构化告警 |
| `src/domains/runtime/engine/dependency_check.py` | 新增 `PNPM_STORE_READONLY_DEGRADE_HINT`，供装配阶段探活告警引用 |
| `help/usage/agent-environment-variables.md` | 登记新增变量与来源 |
| `tests/runtime/test_issue_7600_pnpm_store.py` | 注入 / 显式覆盖 / 只读降级三条路径 |

## 关键决策

1. **store 落 `<TASK_TMPDIR>/pnpm-store`**：会话暂存目录已由 `ensure_session_tmpdir` 做过
   可写/持久回退，`_apply_runtime_env_contract` 运行时它已是最终值；无需再探测挂载可写性。
2. **两套 env 前缀都写**：pnpm 读 `pnpm_config_store_dir`，`npm_config_*` 形态在 pnpm 11 上被
   忽略（实测：`npm_config_store_dir=/tmp/pstore pnpm store path` 仍返回默认 store；
   `pnpm_config_store_dir=/tmp/pstore` 生效）。显式 `env_extra` 写了任一套时，另一套补齐成同一
   路径，避免不同 pnpm 版本读到不同 store。
3. **`PNPM_HOME` 一并注入**：它是 pnpm 的全局 bin/store 根（默认同样落在只读的
   `~/.local/share/pnpm`），改到 `<TASK_TMPDIR>/pnpm-home`。注意 pnpm 在 store 与项目不同盘时
   会把 store 改到项目内 `.pnpm-store`；显式 store 目录优先级更高，故两者都注入。
4. **探活放在 env 装配阶段并当场告警**：`validate_workspace_execution_env` 早于 stream 的
   任务 env 装配（direct 路径还早于会话暂存目录注入），与装配阶段不是同一 env 血缘，不消费
   探活标记；只在最终 task env 上探活并由装配阶段输出一条结构化告警。
5. **fail-open**：仅 Node 依赖安装受影响，业务侧可用 `--config.store-dir` 降级；阻断会误伤同机
   非 Node 任务，故只告警不抛 `DependencyError`。

## 待决策数值

pnpm CLI 探活超时已登记于 `docs/issue-7600/pending-values.md`（PR #5257 第2轮 B2 整改后：
无固定默认值，改由 `GRAPE_PNPM_CLI_TIMEOUT_SECONDS` 配置正数秒超时；未配置/非法时不执行
`pnpm store path` CLI 探活，fail-closed 跳过；`<undecided>` 待 worker 上冷/热启动耗时分布
实测后收敛）。

## 实测证据

- 注入生效：注入后 `pnpm store path` → `<TASK_TMPDIR>/pnpm-store/v11`；`pnpm install` exit 0。
- 显式值保留：`npm_config_store_dir=/custom/store` 不被改写，`pnpm_config_store_dir` 补齐为同值。
- 只读降级：store 指向不可创建路径（`ENOTDIR`）时探活标记 `GRAPE_PNPM_STORE_READONLY=true`，
  装配阶段输出结构化告警，任务继续（无异常抛出）。

## 不在本单范围

`/root/.local/share` 挂载本身的可写性修正（基础设施侧），以及 npm/yarn 缓存（Spec 已排除）。