# 方案：Issue #6034

## 选型

| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 修复位置 | A：上游 atomcode fs world `also_writable`；B：Grape 适配层映射 | B | 本仓库闭环、周期可控；A 需跨仓改动 |
| 写入范围 | 放开任意路径 / 仅会话临时目录 | 仅会话临时目录 | 保持 fence 安全边界 |
| 钩子位置 | `get_env` / `prepare_env` | `prepare_env` | `TASK_TMPDIR` 由 `env_extra` 下发，`get_env` 阶段读不到（同 #948 教训） |

## 实现

1. `engine/atomcode.py`
   - `fence_safe_tmpdir(env, cwd)`：只处理 `TASK_TMPDIR`/`SESSION_DIR` 两把键。
     - 工位内 → 保留；工位外或未声明 → 写 `<cwd>/.tmp` 并建目录 + 写探针；
     - 建目录/探针失败 → 不改 env，返回 `""`（fail-open，不阻断任务）。
     - 原值留存 `GRAPE_ATOMCODE_TMPDIR_ORIGINAL`，映射标记 `GRAPE_ATOMCODE_TMPDIR_MAPPED=1`。
   - `AtomCodeRuntime.prepare_env(env, cwd)` 委托该函数。
2. executor 已对每个后端按 `getattr(backend, "prepare_env", None)` 调用，
   且在 `env_extra` 合并之后 → 无需改 executor 代码即可生效（
   `src/domains/runtime/agents/executor.py::_stream_agent_impl`）。
3. `.gitignore` 增加 `.tmp/`，避免临时产物被 `git add -A` 带进提交。
4. 文档 `help/usage/agent-environment-variables.md`：`TASK_TMPDIR` 行补 atomcode 口径。

## 影响面

- 只影响 atomcode 后端的子进程 env（`TASK_TMPDIR`/`SESSION_DIR` 两键），
  其它后端（opencode/codearts/hermes/codex…）的 `prepare_env` 不存在或不受影响。
- 清理：`session_tmpdir.cleanup_session_tmpdir` 只删 staging 根内路径，新增 `.tmp`
  不进入其白名单；产物随任务工位清理，且不被提交。

## 风险

| 风险 | 缓解 |
|------|------|
| 适配层改变 agent 既有行为 | 保留 `TASK_TMPDIR` 语义，仅改路径来源；原值留存审计 |
| 临时产物误入提交 | `.gitignore` 排除 + 测试断言 |
| 上游 fence 行为差异 | 不改 fence；仅把写入点放进可写根 |