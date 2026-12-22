# Issue #7691 实施方案

1. `os_adapter` 增加平台类型、Windows 临时根解析（`GetTempPathW` 优先，回退 `TEMP`/`TMP`/`LOCALAPPDATA`）与 POSIX/MSYS → Windows 原生路径归一；非 Windows 原样返回。
2. `session_tmpdir` 复用 `os_adapter` 归一能力：
   - `platform_tmpdir`、`inject_session_tmpdir_env` 注入前归一，写入 `TASK_TMPDIR`/`SESSION_DIR`/`TMPDIR`/`TMP`/`TEMP`，保留原始值到 `GRAPE_TASK_TMPDIR_ORIGINAL`。
   - Windows 上外部已声明 POSIX 值先归一再注入；自检失败抛 `SessionTmpdirFallbackError`（含 `platform`、`resolved_path` 与「临时目录不可写」）。
   - `ensure_session_tmpdir` 在 Windows 装配阶段再次归一外部声明值并做可写自检，失败显式报错；Linux/macOS 保持既有回退链。
3. 新增 `tests/runtime/test_issue_7691_windows_tmpdir.py` 覆盖归一、注入、自检失败与 Linux 回归。
