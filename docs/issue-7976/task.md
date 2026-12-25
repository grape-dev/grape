# Issue #7976 任务拆解

1. 新增端到端测试 `tests/api/test_issue_7976_readiness_nonblocking.py`，覆盖两条装配路径与失败降级。
2. 改造 `src/api/health_endpoints.py` 与 `src/api/server_common.py` 的 readiness DB 探测。
3. 重新生成 `configs/async_blocking_baseline.json`。
4. 运行 `check_async_blocking.py`、`check-health-contract.py`、既有健康测试与新增测试。
5. 自审查、提交推送并创建 PR，通知 QA 审查。