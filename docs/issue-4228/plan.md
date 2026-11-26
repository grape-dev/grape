# Plan: Issue #4228 实现方案

基线 `arch-weekly-11-ljt`；开发分支 `feat/issue-4228`。核心思路：**先派生「引擎是否可用」，
再由它同时产出明细 status 与汇总计数**——而不是让计数自己拿一把尺子。判据本身不新造，
全部复用 runtime 域既有唯一真源（`engine_health_ok` / `status_from_probe`）。

## 改动清单

### 1. `src/domains/insight/routes/dashboard.py` — `get_ops_overview`

- 行解包补末列 `rinstalled`（`dashboard_runtime_rows` 新增 `ar.installed`）。
- 顺序调整：先算探活结果 `_probe`（本机内存 `engine_probe` / 远端 DB 列），**再**判在线
  ——原实现先判在线后算探活，探活参与判据必须先算。
- 新增单点判定（每行一次）：

  ```
  _probe_blocked = _rt_dash.probe_blocks_backend(rname, probe_status, probe_error)   # fail-open on exception
  available      = (not _probe_blocked) and _rt_dash.engine_health_ok(
                       cid or 0, rstatus, rhealthy, installed, rlast_seen)
  ```

  - 本机（`cid=0`）：`engine_health_ok` 内部按 `installed && healthy`，
    **不吃**心跳新鲜度（10min 探活间隔 vs 100s 阈值会误判失联，#592）。
  - 远端：`status ∈ {online,active}` + `healthy` + 心跳新鲜。
  - 删掉 `is_online = (cid or 0) == 0 or base_health == "online"`（本单根因行）。
- 明细字段收敛：
  - `list[].status = "online" if available else "offline"`（不再直出 `agent_runtimes.status` 原始列，
    否则汇总与明细仍可能各说各话）；
  - `health`：`available` 时才出负载态（idle/normal/busy/overload）；
    不可用时本机一律 `offline`，远端保留 `recently_lost` / `about_to_gc` / `offline` 细分，
    但「心跳在线却引擎不可用」改判 `offline`——与本条 status 同口径。
- 汇总计数改为**由交付的 list 派生**（在 runtimes 段 try/except 之后、当日统计之前）：

  ```
  runtimes_total  = len(runtime_list)
  runtimes_online = sum(1 for _rt in runtime_list if _rt["status"] == "online")
  runtime_by_mode = 按 list 中 online 行的 mode 累计
  ```

  于是 `online + offline == total == len(list)` 与逐条一致是构造上的恒等式，
  不再是两条独立计算路径碰巧相等。

### 2. `src/domains/runtime/public/__init__.py`

- `dashboard_runtime_rows()`：SELECT 末尾加 `ar.installed`（本机可用性判据的输入；远端不参与）。
- 新增门面 `probe_blocks_backend(engine_name, probe_status, error="") -> bool`：
  委托 `src.domains.runtime.engine.backend_capability.status_from_probe`，
  命中 `BLOCKING_STATUSES`（`degraded` / `unavailable`）即为「跑不了活」。
  - 为什么不是 insight 自己写黑名单：`status_from_probe` 已把 `fail`/`failed`/`spawn_failed`/
    `model_unreachable`/`skip+not installed` 分门别类映射成四态，#1487 的教训就是两侧各拿一把尺子。
  - 为什么 `pending`/`unknown` 放行：未探过不等于不可用，画成离线会制造反向误报
    （与 #3592「别把未知画成 0」同一原则）。

### 3. 测试 `tests/insight/test_issue_4228_runtime_online_convergence.py`

| 用例 | 断言 |
|------|------|
| 本机未安装（installed=0 / probe skip+not installed） | `online=0, offline=1`，`list[0].status="offline"`、`health="offline"` |
| 本机健康 | `online=1`，`list[0].status="online"`、`health="idle"` |
| 远端心跳超时（status=online，last_seen 10min） | 改前 `derive_runtime_health → recently_lost` 不计在线；改后同为 `offline`，`health="recently_lost"` |
| 混合 5 条（本机未安装/本机健康/远端新鲜/远端超时/远端探活失败） | 逐条 status 正确，`online=2/offline=3`，`online+offline==total==len(list)`，`by_mode` 合计==online |
| 源级守卫 | 根因行 `(cid or 0) == 0 or base_health == "online"` 不得回潮；计数必须 `sum(... for _rt in runtime_list ...)` |
| 门面单测 | `skip+not installed`/`failed`/`spawn_failed` → True；`pending`/`ok`/未纳管引擎 → False |

### 4. 文档
`docs/issue-4228/{spec,plan,task}.md`（仓库内索引副本）。

## 5. 影响面核对（Spec「相关」项）

| 消费点 | 结论 |
|--------|------|
| `src/domains/insight/observability/metric_rollup.py` `runtimes_online` | 取 `online_credential_count_any()`（`runtime_credentials` 心跳窗口），**凭据口径**，天然不含 `credential_id=0` 的本机行，不改 |
| `src/domains/insight/observability/alerts.py` `runtimes_online` | `alerts_credential_heartbeats()` 逐凭据 `derive_runtime_health`，同上属凭据口径，不改 |
| `task_failure_rate` 分母 | `alerts.py:_platform_metrics`/`_rate` 用 task 计数（`_bad / tot`），与 `runtimes.online` 无关 |
| 前端 `ObservabilityView.vue` | 运行时表只消费 `health`/`probe_*`/`running`/`device_name`，**不读** `list[].status`；KPI 读 `runtimes.online/total`（口径修正后更准，字段不变） |
| `src/api/frontend/shell` 与 JS | 无 `runtimes.list[].status` 消费者（全前端 grep） |
| 关联仓库 `grape-dev/grape-admin` | 全仓 grep `ops/overview` 无命中 → 零改动、不建关联仓 PR |

## 6. 风险与回滚

- 口径变化只影响「引擎可用」语义下的在线率：远端 `healthy=0` 或探活阻断的实例由 online 变 offline，
  这是 Spec 期望的方向；如需旧口径可回退本 commit（单文件 + 门面，无数据迁移）。
- 无 DDL / 数据迁移；`installed` 列早已存在于 `agent_runtimes`，仅补齐 SELECT。