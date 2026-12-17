# Task: Issue #6670

- [x] 新增 `recovery_attempts` 列与迁移 `202612140002`
- [x] no-session 扫描器：拉黑上次引擎、回池改派、统一预算判定
- [x] recover-orphans 无会话分支同样拉黑/改派，不再直接判死
- [x] no-progress 重派消耗同一预算，预算耗尽收口
- [x] 新增 `tests/runtime/test_6670_no_session_blacklist.py` 覆盖换引擎、TTL、预算合并
- [x] 回归 no-session/no-progress/recover-orphans/backend 熔断相关测试
