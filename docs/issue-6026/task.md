# Task Breakdown: Issue #6026

- [x] T1 新增 `src/kernel/account_security.py`（错误码/特征/文案/任务识别）
- [x] T2 `VcsApiClient._do_request` 上游 400 安全策略结构化映射
- [x] T3 `git_repo_api._vcs_req` 网关层同一映射（CLI 回帖路径）
- [x] T4 `stall_observe` 新增 `account_security` 阻塞类
- [x] T5 `service.complete_task`：blocked 终态 + errors + 事件可见
- [x] T6 `direct_executor`：与 worker 收尾同口径
- [x] T7 降级发布：机器人身份 → 调用方身份 → 平台内记录（含事件深链）
- [x] T8 dashboard `error_code_counts` + i18n 文案
- [x] T9 新增测试 `tests/runtime/test_issue_6026_account_security_blocked.py`
- [x] T10 运行相关回归测试与 lint / 架构检查