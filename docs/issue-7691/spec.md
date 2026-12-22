# Issue #7691 — Windows runtime 任务临时目录按平台解析为原生可写路径

## 目标
Windows 任务装配时把临时目录解析/归一为 Windows 原生可写路径，注入 `TASK_TMPDIR`、`SESSION_DIR` 与标准临时变量（`TMPDIR`/`TMP`/`TEMP`），并在装配期做可写自检；Linux/macOS 行为保持不变。

## 范围
### In Scope
- `src/domains/runtime/engine/os_adapter.py`：Windows 原生路径归一（`/tmp`、`/<盘符>/`、`/cygdrive/<盘符>/`），临时根优先 `GetTempPath` 并回退 `TEMP`/`TMP`。
- `src/domains/runtime/engine/session_tmpdir.py`：注入与装配前归一，写入标准临时变量；Windows 装配期可写自检失败抛 `SessionTmpdirFallbackError`，携带平台类型与解析后路径。
- 兼容变量 `GRAPE_TASK_TMPDIR_MSYS` / `GRAPE_SESSION_DIR_MSYS` 供 bash 习惯参考，落盘工具一律使用原生路径变量。

### Out of Scope
- 业务命令自身落盘逻辑、技能/runbook 路径转译、Linux/macOS 临时目录策略。

## 验收标准
- [x] Windows 任务 `TASK_TMPDIR`/`SESSION_DIR`/标准临时变量为原生可写路径，原生 `python`/`grape` 可落盘。
- [x] MSYS 风格声明值在注入与 `ensure` 装配阶段均归一为原生路径，不沿用字面 `/tmp`。
- [x] 装配期可写自检失败显式报错，信息含平台类型与解析后路径。
- [x] Linux/macOS 路径与注入行为不变，现有测试通过。
