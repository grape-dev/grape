# Issue #4328 任务拆解（Task）

| # | 任务 | 文件 | 验证 |
|---|------|------|------|
| 1 | RED：新增字符串 ident 候选 / 脏单隔离 / hook 异常隔离用例 + `int(issue_number)` 守卫 | tests/runtime/test_pipeline_reconcile.py | 未修复代码上按预期红 |
| 2 | GREEN：`_issue_state` 去 `int()`、注解 `str \| int` | pipeline_reconcile.py | 字符串 ident 用例通过 |
| 3 | GREEN：循环体抽 `_advance_task` + 任务级 try/except + `errored` 计数 | pipeline_reconcile.py | 脏单隔离用例通过 |
| 4 | GREEN：连续全错升级告警 + span/log 补 `errored` | pipeline_reconcile.py / server_tasks.py | 计数与日志断言 |
| 5 | GREEN：清理 `_resolve_issue_task_id` 385/392 残留 | routes/tasks.py | 守卫用例转绿 |
| 6 | 守卫扩展：`test_s76` 文件清单含 pipeline_reconcile.py | test_s76_ident_and_display_closure.py | 守卫用例通过 |
| 7 | 回归：reconcile / s76 / s73 用例全绿 | — | pytest 全通过 |
| 8 | 自审查（5 轴 + 开源前置增量检查）→ commit/push → 建 PR → Issue 评论 → A2A QA → tasks complete | — | runbook Step 5-8 |