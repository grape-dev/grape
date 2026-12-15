# Issue #6181 Task 拆解

- [ ] T1 新增 `A2A_ISSUE_TERMINAL_IGNORABLE` 结构化错误码（repo_key）。
- [ ] T2 `check_issue_lifecycle` 派生并回填 `terminal_type`/`gitcode_state`/`consistent`/
      `recovery_action`/`ignorable`/`ignore_code`（所有返回分支）。
- [ ] T3 `check_issue_state_consistency` 透出新增字段。
- [ ] T4 webhook 拒单响应 `extra`/`detail`/`message`/`hint` 透出结构化字段与忽略语义。
- [ ] T5 更新 `help/api/12-a2a.md` 与 `help/api/openapi-baseline.json` 契约。
- [ ] T6 新增 `tests/api/test_issue_6181_a2a_terminal_structured.py` 组合测试。
- [ ] T7 运行既有 5990/6047/6102 测试 + 新增测试 + `make lint` + `scripts/check-arch.py`。