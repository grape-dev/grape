# Tasks: Issue #6738

1. [x] 代码线索考察：`opencode_wrapper.py` 主/retry 路径、`_ndjson_common.run_once`、`engine/opencode.py` stdin 策略。
2. [x] 红：新增 `tests/runtime/test_issue_6738_opencode_wrapper_stdin.py`（`-` 开头 / 普通 prompt / retry 三例），先在未修复基线上确认变红。
3. [x] 绿：`run_once` 增加 `stdin_text` 与独立写入线程；wrapper 主/retry 两路径改走 stdin。
4. [x] 回归：`tests/runtime/test_issue_6738_opencode_wrapper_stdin.py`、`tests/sandbox_contract` 通过。
5. [x] 自审查（5 轴 + pre-pr 增量检查）→ 建 PR（base=dev-zj）→ Issue 评论 → A2A QA。