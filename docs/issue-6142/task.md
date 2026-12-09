# Task: Issue #6142

> Target Branch: `weekly-mys`

- [x] T1 `_vcs_error_map.py` 共享限流口径：重试提示常量、`upstream_retry_after()`、`rate_limited_message()`、`host_rate_limited_detail()`
- [x] T2 `repos.py` 预检 `RuntimeError` 分支改用 `_classify_host_error(e)`，429 → 429 + Retry-After
- [x] T3 `_host_http_error_code` 识别 `RATE_LIMITED`，保证诊断码口径一致
- [x] T4 新增 429/Retry-After/404/401/403/5xx 回归与端到端 429 用例
- [x] T5 回归相关 mgmt 测试 + ruff + arch 检查