# Task: Issue #6976

- [x] 谓词 `is_client_abort_error`（ClientDisconnect + h11 message 白名单等值）
- [x] 全局兜底分流：WARNING + 499 + reason=client_abort（不调 log_api_error）
- [x] 单测 `tests/api/test_issue_6976_client_abort.py`（降级/不回归/真实 500/反向）
- [x] 回归：tests/api 既有异常处理器测试（4248/6292/4295）通过
