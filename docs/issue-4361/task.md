# Issue #4361 任务拆解

- [x] 迁移：`takeover_sessions` 增 `lease_expires_at` / `last_heartbeat_at` / `generation`（schema_ddl + migrations + register_migration）。
- [x] `takeover.py`：租约常量与 `renew_takeover_lease()`；会话创建写三字段；`generation` 同 event 递增。
- [x] `takeover.py`：`assert_run_generation()` + finish/request-finish 代际围栏（未携带/存量不围栏）。
- [x] `mgmt/routes/takeover.py`：status/progress/attach/renew 四路径续租；Finish/Progress/RequestFinish 体透传 generation。
- [x] 新增 `engine/sweep_takeover_lease.py`：过期扫描 → expired（代际+1）→ revoke → 事件回落 queued → 审计 → redispatch；失败收敛 failed。
- [x] `server_tasks`：Event 进程启动/停止租约 sweeper loop。
- [x] `runtime/public`：门面转发新助手。
- [x] 测试：续租刷新、旧代 409 不覆盖事件、sweeper 回收回落、审计落盘、未携带 generation 兼容、正常租约不被误杀。
- [x] 文档：`docs/issue-4361/{spec,plan,task}.md`。