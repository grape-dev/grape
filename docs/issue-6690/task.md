# Task: Issue #6690

- [x] kernel：`observe_blocked` 按 `(branch, operation_key)` 分桶，同窗口单条 ERROR + window_count 字段；后续拦截 INFO 采样；窗口滚动清零。
- [x] kernel：`operation_key` 归一（结构化优先，文本前缀兜底）；`window_count()` 汇总口径保持。
- [x] api：`_release_guard_reject` 传 `operation_kind` / `target_ident`；九处调用点接入。
- [x] api：拦截日志补 session_key / task_issue / target_ident（originating task 归属）。
- [x] runtime：`resolve_session_task_issue` 复用 `normalize_issue_ident` 判形态；非法号 keep asserting + 结构化告警。
- [x] runtime：`_task_issue_card_exists` 只读探测（路由同 `_read_task_issue_id`）；无卡片 keep asserting、不可达 fail-open。
- [x] tests：kernel 去重/隔离/滚动用例；runtime keep asserting/归属/不回归用例；既有用例同步更新。
