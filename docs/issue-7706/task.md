# Issue #7706 — 任务拆解

- [x] T1 复现根因：两处 `reversed(get_events)` 与倒序契约相反。
- [x] T2 修正 `issue_resume_core` 最近完成节点扫描。
- [x] T3 修正 `_resolve_continuation_target` 兜底扫描与 resume 目标判定。
- [x] T4 新增回归/边界用例 `tests/runtime/test_issue_7706_clarify_resume_target.py`。
- [x] T5 跑相关测试与门禁电池、自审查、建 PR。