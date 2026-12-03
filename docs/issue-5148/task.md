# Task: Issue #5148

- [ ] T1 跨流水线成功响应补齐 `event`（webhook.py `_cross_pipeline_handoff`）。
- [ ] T2 新增三分支回归测试（新建即时 / 延迟命中 / 真实不存在）。
- [ ] T3 运行 `tests/runtime/test_issue_5148_a2a_new_event_downstream.py`、`test_a2a_response_contract.py`、`test_issue_329_cross_pipeline.py`。
- [ ] T4 `make lint` + `python3 scripts/check-arch.py`。