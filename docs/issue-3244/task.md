# Task 拆解：Issue #3244

- [x] 阅读 Spec 与 `finish_takeover` 现有幂等分支实现。
- [x] 幂等分支按状态细分：`expired` / `aborted` / 未知终态 → 409 结构化错误；`finished` 保持幂等。
- [x] 新增测试 `tests/runtime/test_issue_3244_takeover_finish_status.py`：
  - expired → 409 `session_expired`，含恢复指引，不写事件终态。
  - aborted → 409 `session_aborted`。
  - active → 正常 finish（事件终态 + finished）。
  - finished 重复 finish → `changed:false` 幂等。
- [x] 回归：`tests/test_takeover_flow.py`、`tests/runtime/test_issue_4361_takeover_lease.py`。