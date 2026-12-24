# Task：Issue #6860

- [x] `event_store.latest_failed_event_for_issue` 读取最近 failed 事件分型证据。
- [x] 新增 `terminal_failed_recovery`：可重试/业务侧分型、10 分钟防抖、24h 上限、Issue 回帖。
- [x] 终态守卫 `failed` 分支接入恢复入口（`cancelled`/bot 不变）。
- [x] 回归测试覆盖五条路径 + 防抖 + 上限。
- [x] 既有 `test_issue_6845_resume_comment` 通过。