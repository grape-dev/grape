# Plan: Issue #7580

## 方案
- `engine/session_tmpdir.py`
  - 新增 `GRAPE_TASK_LOG_DIR` / `WORKSPACE_LOG_DIR_NAME` / `workspace_task_logdir()`。
  - `ensure_session_tmpdir` 在工作区可用时创建 `<workspace>/.tmp/<task-key>/logs`（0o700）并下发；工作区不可写回退 `<TASK_TMPDIR>/logs`。
  - 日志目录并入任务环境文件事实源（跨 bash 块同值）；`cleanup_session_tmpdir` 清理时移除该环境键，目录随工作区暂存目录回收。
- `engine/cleanup.py`
  - 新增 `_tmp_dir_in_use(path, now, ttl)`：根 mtime 超 TTL 时再看子项 mtime，命中近期写入即视为占用（遍历上限内保守保留）。
  - `_sweep_opencode_tmpdirs` 与 `_sweep_tmp_residuals` 固定前缀分支接入占用判定，并对当前 `TASK_TMPDIR`/staging 根做保护。
  - `_sweep_tmp_residuals` 增加测试用 `now`/`dir_prefixes`/`file_targets` 入参（默认行为不变）。
- `help/usage/agent-environment-variables.md`
  - 环境变量总表新增 `GRAPE_TASK_LOG_DIR` 行；会话暂存目录章节补充长时日志落点与回收口径。

## 风险与缓解
| Risk | Impact | Mitigation |
|------|--------|-----------|
| 追加写不改目录 mtime 导致误删 | High | 子项 mtime 占用判定 + 遍历上限保守保留 |
| 日志目录进入交付 diff | Med | 位于 `.tmp/`，沿用既有排除（`.gitignore` / `_DIRT_IGNORE_PREFIXES`） |
| 工作区不可写 | Low | 回退任务暂存 `logs/`，仍可追溯 |
