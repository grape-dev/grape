# Task: Issue #7535 实施拆解

1. **候选治理**（`src/kernel/gsb/client.py`）
   - 模块级候选健康表 + TCP 探测 + TTL 重探；
   - `_candidates()` 按「有其它候选则回退地址需探测可达」收敛；
   - 测试：回退地址不进轮转、ConnectError 候选摘除后不再被请求。
2. **预算 + 熔断**（`client.py::_request`）
   - `deadline` / 单候选 `timeout`；服务级熔断 open/半开/closed；
   - 全失败单条事件日志；
   - 测试：总耗时 ≤ 预算、单候选 ≤ 上限、熔断三态、写歧义语义不变、日志含全部候选。
3. **自检可观测**（`selftest.py` / `metrics.py`）
   - `gsb_selftest_failures_total` + `gsb_selftest_consecutive_failures` + `selftest_snapshot()`；
   - 测试：失败计数递增、连续轮数正确、快照字段完整。
4. **健康与告警**（`src/api/server_common.py` / `deploy/alerts.yml`）
   - `/health` 暴露 `gsb_selftest`，严格就绪开关默认关闭；
   - 连续 ≥2 轮失败告警规则；
   - 测试：`/health` 含字段、规则文件命中 expr。
5. **insight 背压**（`routes/internal.py` / `observability/rollup.py` / `observability/alerts.py`）
   - 内部端点改同步 `def`（线程池执行）；缩短 `db_lock` 临界区；
   - 测试：路由不再在事件循环执行同步 DB（结构性守卫）。