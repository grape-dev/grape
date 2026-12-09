# Task Breakdown: Issue #6132

- [x] `src/kernel/workspace_errors.py`：磁盘/容量错误码单一来源 + 文本判据
- [x] `repogit`：`classify_repo_base_error` 磁盘分支 + 常量再导出
- [x] `repogit`：`worktree_add_error_code` / 失败现场 / 拒绝降级写 `WORKSPACE_NO_SPACE`
- [x] `repogit`：目录创建、基线 checkout、repo_base 异常路径容量归因
- [x] `failure_info`：工作区错误码集合 + 磁盘文本判据，保留 `upstream_error_type`
- [x] `backend_health`：容量类独立冷却（复用熔断/认领排除）
- [x] `service.fail_task`：容量失败 → `_note_capacity_failure` 打主机标记
- [x] `events_view`：`task_failed.detail` 前缀携带 `error_code` / `error_type`
- [x] `tests/runtime/test_issue_6132_disk_capacity_errors.py` 新增用例
- [ ] lint / check-arch / AGENTS.md 指定运行时门禁
- [ ] 提交 + 建 PR + Issue 评论 + A2A QA