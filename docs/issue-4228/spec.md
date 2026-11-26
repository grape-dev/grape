# Spec: Issue #4228 — 驾驶舱 runtimes.online 把本机引擎恒算在线，与同响应 status=offline 自相矛盾

> 评级：ready（维持） | 目标开发分支：**arch-weekly-11-ljt** | 本文件为仓库内实现索引副本（Issue 已发布 Spec）。
> 关联仓库 `grape-dev/grape-admin`：本实现零改动（其代码不消费 `/api/dashboard/ops/overview`，见 plan.md §5）。

## 现象（arch-weekly-11-ljt 实测，缺陷仍在）
`GET /api/dashboard/ops/overview` 同一响应内自相矛盾：`runtimes.online=1, offline=0`，
而 `runtimes.list[0].status="offline"`、`healthy=false`、`probe_error="not installed"`。

## Objective
- 修复 ops/overview 的 runtimes 汇总计数与明细判据不同源：本机引擎（`credential_id=0`）
  在 `installed=0` / 探活失败时仍被计为在线。
- 价值：运维驾驶舱是平台可观测的权威大盘，口径矛盾会直接误导在线率与人工判断。
- 成功标准：同响应内 `online + offline == total == len(list)`，且与 `list[].status` 逐条一致。

## Scope

### In Scope
- `src/domains/insight/routes/dashboard.py` `get_ops_overview`：
  - 删除 `is_online = (cid or 0) == 0 or base_health == "online"` 的无条件在线兜底；
  - 每条引擎派生一个「可用」布尔值，`list[].status` 与汇总计数**都由它产出**
    （计数再由 list 累计，Spec 方案 A：统一判据 `installed && healthy && 探活未失败`）；
  - 不可用引擎的 `health` 明细列同步收敛（不再出现 `status=offline` 但 `health=idle`）。
- `src/domains/runtime/public/__init__.py`：
  - `dashboard_runtime_rows` 增列 `ar.installed`（本机判据的输入）；
  - 新增门面 `probe_blocks_backend()`，把「探活失败 = 引擎跑不了活」的判定留在 runtime 域
    （复用 #3928 `backend_capability.status_from_probe` 的 `BLOCKING_STATUSES`），
    insight 不另抄一份 probe 状态黑名单（#1487「各拿一把尺子」的根因）。
- 测试 `tests/insight/test_issue_4228_runtime_online_convergence.py`：三场景验收 + 混合一致性 + 源级守卫。

### Out of Scope
- 方案 B（拆 `heartbeat_online` / `engine_available` 两字段、前端分列展示）：后续展示细化，
  本单只保证收敛后拆分更自然，不新增字段。
- `agent_runtimes.status` 生产侧语义变更（#1496 已关闭的同根因域，本单不动事实生产）。
- 远端引擎认领闸门（`_check_pool_engines_reachable` 对 probe 更严）语义调整。

## Technical Approach
1. 判据单源：健康可达复用 `engine_health_ok`（#592/#259/#1487）——
   本机 `installed && healthy`（不判心跳新鲜度），远端 `status ∈ {online,active}` + `healthy` + 心跳新鲜。
2. 探活闸门：`probe_blocks_backend(engine_name, probe_status, probe_error)`；
   `pending`/`unknown`（未探过、未纳管引擎）不判死——不把「没探过」画成「离线」；
   `not installed` 由 `installed=0` 表达，不重复扣分。
3. 计数由明细派生：`runtimes_total = len(runtime_list)`、
   `runtimes_online = sum(status == "online")`、`by_mode` 同源累计。

## Acceptance Criteria
- [ ] 本机引擎 `installed=0` / `probe_error="not installed"` → `online=0, offline=1`，与 `list[0].status` 一致。
- [ ] 本机引擎健康 → online/offline 与 list 逐条一致（N 条，online+offline=N）。
- [ ] 远端引擎心跳超时回归：online/offline 与改前一致（`recently_lost` 不计在线）。
- [ ] 现有测试通过；新增测试覆盖上述三场景。

## Risks & Mitigations
| Risk | Impact | Mitigation |
|------|--------|------------|
| 消费 `runtimes.online` 的看板/告警口径变化 | Med | 全仓检索消费点逐一核对（plan.md §5）：alerts/metric_rollup 的 `runtimes_online` 是凭据心跳口径，不同域；`task_failure_rate` 分母是 task 计数，与本字段无关 |
| `list[].status` 由原始列改为派生值 | Low | 前端只消费 `health`/`probe_*`（grep 实证）；`health` 保留 `recently_lost`/`about_to_gc` 细分 |
| 远端 probe 失败但心跳新鲜被改判离线 | Low | 与 Spec 判据一致（引擎可用 ≠ 设备心跳在线）；#3928 四态已定义为「跑不了活」 |