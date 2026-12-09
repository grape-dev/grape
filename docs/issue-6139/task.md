# Issue #6139 Task — 一期任务拆解

- [x] notify.py：`_write_conv_note` 会话模板唯一实现
- [x] notify.py：`notify_issue_event_async`（统一入口异步版）
- [x] notify.py：`notify_issue_event` 兼容扩展 `issue_title/pr_titles`
- [x] issues_center.py：三族协程收敛为 `_run_notify_event` + 薄适配器
- [x] service.py：`_notify_terminal_failure` + `FAILURE_ALERTED{epoch}` 防抖
- [x] service.py：`fail_task` 终态接 error 通知（无归属人兜底仓库群）
- [x] 新增 `tests/runtime/test_issue_6139_notify_unify.py`
- [x] 回归：handoff 基线 / im notify 既有用例 / lint / check-arch
- [ ] 二期（独立 PR）：notify 瘦身 + 响应收窄