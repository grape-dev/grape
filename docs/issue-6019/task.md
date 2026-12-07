# Task Breakdown: Issue #6019

- [x] `command_paths.py`：多 heredoc 顺序消费 + 等长掩码
- [x] `command_paths.py`：`is_file_write_command` / `command_for_process_scan`
- [x] `stall_observe.py`：写文件正文/路径不参与长驻关键字扫描
- [x] `tests/runtime/test_issue_6019_write_payload.py` 回归用例
- [x] 既有 command_paths / command_audit / stall_observe 用例回归
- [ ] lint / check-arch / AGENTS.md 指定运行时门禁
- [ ] 提交 + 建 PR + Issue 评论 + A2A QA