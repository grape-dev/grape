# Task: Issue #5270

| # | 任务 | 文件 | 验收 |
|---|---|---|---|
| 1 | 工序意图识别 + pass 分支放行 | `src/domains/runtime/engine/qa_verdict_dispatch_guard.py` | 纯工序 allow / 代码修复 block |
| 2 | 结构化拒绝字段 | `src/domains/runtime/routes/webhook.py` | 含 verdict_head/pr_live_head/aligned/criterion/force |
| 3 | force 专属审计 + 白名单登记 | `webhook.py` / `src/domains/mgmt/auth/audit.py` | `a2a_qa_verdict_force_bypass` 可查 |
| 4 | runbook | `docs/openapi/12-a2a.md` | 触发条件/误报/force 边界 |
| 5 | 测试 | `tests/runtime/test_issue_5270_qa_verdict_procedure_dispatch.py` | 工序放行/错误可读/force 审计 |
| 6 | 回归 | `tests/runtime/test_issue_5034_qa_verdict_dispatch_gate.py` | 原有用例保持绿 |