# Task: Issue #6976

- [x] 谓词 `is_client_abort_error`（ClientDisconnect + h11 message 白名单等值）
- [x] 全局兜底经谓词分流：WARNING + reason=client_abort（不调 log_api_error；ClientDisconnect 保留 499+INFO）
- [x] 单测 `tests/api/test_issue_6976_client_abort.py`（build_app 真实装配链 + send 阶段形态/不回归/真实 500/反向）
- [x] 回归：tests/api 既有异常处理器测试（4248/6292/4295）通过
