# Tasks: Issue #6650

1. [x] 代码线索考察：`stream_execute` / `_run_acp_session` 两处收尾调用、`_ACPSimpleClient.consume_pending_errors` 定义、`_prompt_error_events` 现有错误载荷口径。
2. [x] 红：新增 `tests/runtime/test_issue_6650_hermes_pending_errors_optional.py`，在未修复基线上两条用例均变红（复现 `AttributeError` 与 `exit_code=-1`）。
3. [x] 绿：`hermes_acp.py` 新增 `_consume_pending_prompt_errors` 并替换两处调用。
4. [x] 回归：新用例 2 passed；`test_issue_6128_*` / hermes 存量用例通过。
5. [ ] 自审查（5 轴 + pre-pr 增量检查）→ 建 PR（base=dev-liufei）→ Issue 评论 → A2A QA。