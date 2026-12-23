# Task: Issue #3964

1. [x] 新增 `a2a_dispatch_refresh`：重复派发判定、上下文刷新、redispatch/stale 标记。
2. [x] 接入 `run_a2a_dispatch` 派发前窗口（复用交付 sha，异常降级）。
3. [x] 契约 `a2a_handoff.schema.json` 增补可选字段。
4. [x] 测试 `tests/runtime/test_issue_3964_redispatch_refresh.py`（刷新/标记/降级/契约）。
5. [x] 回归：sha authority、目标 base、PR 锚点、webhook redispatch 既有用例。
6. [x] 自审查 + PR + A2A QA。
