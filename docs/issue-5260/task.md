# Task：Issue #5260

- [x] a2a_dispatch_idempotency：后续语义判定 + 替代指引 + 留痕扩展
- [x] webhook：closed 门禁放行/结构化拒绝 + payload 标记 + 回流豁免调用
- [x] a2a_terminal_guard：`_closed_followup` 豁免
- [x] issues_center：`resume_issue_for_closed_followup`
- [x] 契约 / A2A 文档 / coding→qa runbook
- [x] 单测：`tests/runtime/test_issue_5260_closed_issue_followup.py`
- [x] 回归：`test_issue_4909/4913/2555`（2555 cancelled 用例为基线既有失败，与本改动无关）
