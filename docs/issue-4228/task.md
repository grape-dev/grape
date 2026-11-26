# Task: Issue #4228

> 基线 `arch-weekly-11-ljt`｜分支 `feat/issue-4228`｜关联仓库 `grape-dev/grape-admin` 零改动

- [x] T1 复核基线缺陷仍在：`dashboard.py:954` 仍为 `is_online = (cid or 0) == 0 or base_health == "online"`；
      `list[].status` 仍直出 `agent_runtimes.status`；`online/offline` 仍由 `runtimes_online` 拼。
- [x] T2 `dashboard_runtime_rows` 增列 `ar.installed`（本机可用性判据输入）。
- [x] T3 `runtime.public.probe_blocks_backend()` 门面（复用 #3928 `status_from_probe` + `BLOCKING_STATUSES`）。
- [x] T4 `get_ops_overview` 行级单点判定 `available = !probe_blocked && engine_health_ok(...)`，删除本机无条件在线兜底。
- [x] T5 `list[].status` / `health` 与 `available` 同口径（不可用引擎不再出现 idle/online 的假健康态）。
- [x] T6 汇总计数由 list 派生（`total=len(list)`、`online=sum(status=="online")`、`by_mode` 同源）。
- [x] T7 `tests/insight/test_issue_4228_runtime_online_convergence.py`（6 用例：三场景 + 混合一致性 + 源级守卫 + 门面）。
- [x] T8 影响面核对：metric_rollup / alerts 的 `runtimes_online` 为凭据心跳口径（不同域，不改）；
      `task_failure_rate` 分母为 task 计数；前端只消费 `health`/`probe_*`，不读 `list[].status`。
- [x] T9 关联仓库 `grape-admin` 全仓 grep `ops/overview` 无命中 → 无需建分支/PR。
- [x] T10 文档 `docs/issue-4228/{spec,plan,task}.md`。
- [x] T11 回归验证（tests/insight + tests/runtime 相关套件 + `make lint` + `scripts/check-arch.py`）、
      自审查、敏感信息增量扫描、建 PR、A2A QA。