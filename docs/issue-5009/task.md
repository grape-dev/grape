# Tasks — Issue #5009

- [ ] T1 在 `cloud_base.py` 增加 `health_failure_reason` / `split_health_result` 与 `CloudProviderBase.health()` reason 填充。
- [ ] T2 `cubesandbox.py`：`_do_health_check` 与 `health_check` 接入分类器（endpoint 缺失 / SDK 缺失 / 网络 / HTTP / 非 ok 状态）。
- [ ] T3 `devbox.py`：`_do_health_check` 与 `health_check` 接入分类器（含 3s 超时兜底）。
- [ ] T4 新增 `tests/runtime/test_issue_5009_health_check_reason.py`：可达 / 超时或拒绝 / HTTP 非 2xx / SDK 或配置缺失 + 分类优先级 + healthy 语义兼容。
- [ ] T5 回归：相关 sandbox 测试 + `make lint` + `python3 scripts/check-arch.py`。