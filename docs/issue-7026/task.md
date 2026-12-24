# Issue #7026 任务拆解

| # | 切片 | 提交 | 测试 |
|---|------|------|------|
| 1 | handoff_guard：RECOVERED 常量 + CARRY_CODES 收敛 + mark_handoff_recovered | feat | test_handoff_guard.py |
| 2 | service.complete_task 单点调用（终态写入前） | feat | test_handoff_complete_endpoint.py + test_issue_5425 |
| 3 | runtime.public 指标口径收紧 | feat | test_issue_5484_completed_no_handoff_alert.py |
| 4 | 文案：insight 种子规则 / docs / deploy alerts.yml | feat | 文案断言 |

一次性验证命令：
`python -m pytest tests/runtime/test_handoff_guard.py tests/runtime/test_issue_5425_handoff_resume.py tests/runtime/test_handoff_complete_endpoint.py tests/insight/test_issue_5484_completed_no_handoff_alert.py tests/kernel/test_handoff_metrics.py -q`
