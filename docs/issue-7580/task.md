# Tasks: Issue #7580

1. `GRAPE_TASK_LOG_DIR` 注入与工作区日志目录创建（`session_tmpdir.py`）
2. 任务结束清理与任务环境文件事实源覆盖日志目录
3. sweeper 占用判定：追加写不改目录 mtime 时执行期不回收（`cleanup.py`）
4. 文档：环境变量总表 + 会话暂存目录章节
5. 测试：日志目录生命周期 / 执行期不回收 / 结束后统一回收（`tests/runtime/test_issue_7580_task_log_dir.py`）
6. 自审查（5 轴 + 开源前置增量检查 + 七项电池）→ PR → A2A QA
