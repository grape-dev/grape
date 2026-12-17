# Task: Issue #6841

| # | 任务 | 产出 | 状态 |
|---|------|------|------|
| 1 | 写 V2/V1 用例（先红） | `tests/runtime/test_issue_6841_engine_model_opencode_v2.py`（8 例，实现前 7 红） | done |
| 2 | provider 块 V2 优先/V1 回退 | `engine_model.py::read_opencode_model_config` | done |
| 3 | `{file:...}` 密钥解析 + 失败降级 warning | `engine_model.py::_resolve_opencode_key` | done |
| 4 | 回归：3820 / 3822 / 6021 / 6445 / root_model_keys | 110 passed；基线既有失败 `test_issue_4526_registration_alignment.py` 两例与本改动无关 | done |
| 5 | 自审查（5 轴 + 增量敏感扫描 + uid 自检） | 敏感扫描 0 命中，无新增持久化 id | done |
| 6 | 建 PR → Issue 评论 → A2A QA → tasks complete | PR #3809 / Issue 评论 / A2A seq 249655 | done |