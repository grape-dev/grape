# Spec: Issue #4336 — 预聚合指标读侧近 2 小时全空

## Objective

修复 obs 预聚合（`obs_metric_rollup`）读侧近 2 小时全空：minute 桶停滞后趋势整段为 0，
与 24h KPI、真实任务完成事实矛盾。目标是让近 2 小时分钟桶连续、读侧滞后可量化可告警，
总览 `charts.source` 与数据一致。

## 范围

### In Scope

- 写侧 `src/domains/insight/observability/metric_rollup.py`
  （`catch_up` / `missing_buckets` / `compute_bucket` / `write_bucket`）。
- 读侧 `/api/obs/metrics/series`（`series()`）与 `overview.py` rollup 读取 / live 回退。
- `src/kernel/owner_db.py` 在 insight 域连接不可解析时的显式行为。
- 自监控 `obs_rollup_lag_minutes` 暴露到 `/metrics` 并配置 >10min 告警。

### Out of Scope

- 不改其它指标口径；不重建历史全量桶；不改 rollup 表结构。

## 取证结论（代码级，2026-11-25）

本工作区无生产库连接（`GRAPE_DSN_INSIGHT` 未注入），因此以读写路径代码取证：

1. 写侧 `catch_up` 经 `db_pair("insight")` 写入 insight 属主库（insight 进程为 `current_domain()`）。
   其日志 `minute_done: 1 / rows: 35` 表示每 tick 都在落桶，写侧不停摆。
2. 读侧 `series()` / `overview_trends()` 同样调用 `db_pair("insight")`。但在**非 insight 进程**
   （对外 `/api/obs/*` 由主 API 进程承载）且该进程未解析到 `GRAPE_DSN_INSIGHT` 时：
   - `db_registry.domain_db("insight")` 返回 `None`；
   - `owner_db._OwnerDB._conn()` 会**静默回落进程库**（`session_manager.db`）；
   - 进程库上的 `obs_metric_rollup` 是空表/旧视图，异常被 `except` 吞成空结果。
3. 于是出现「写侧有、读侧无」：唯一根因判定为**读写分库（候选①）**，而非空桶冻结；
   空桶冻结作为次级防御（最近零值桶可重算）一并加固。

## 期望行为

1. 读路径在 insight 域连接不可用时**必须显式**：记录 error 日志并在响应元数据中标记
   `available=false`；总览则回退 live，禁止把静默空结果当作真实数据。
2. rollup 末端桶滞后超过 10 分钟时，总览回退 live，不展示全 0 趋势。
3. 近 N 个零任务/零 token 的分钟桶允许重算，避免源抖动时一次性写死的 0 长期冻结。
4. `/metrics` 暴露 `obs_rollup_lag_minutes`（now - 末端分钟桶），>10min 触发告警。

## 验收标准

- [ ] 取证结论落 Issue：明确读写分库为唯一根因（代码路径证据）。
- [ ] `--hours 2 --resolution minute` 读到连续桶；`--hours 6` 末端桶滞后 ≤2 分钟。
- [ ] 总览 `charts.source` 与数据一致；rollup 空/滞后时回退 live，不展示全 0。
- [ ] `obs_rollup_lag_minutes` 存在且 >10min 触发告警。
- [ ] 单测覆盖读写同库解析、DSN 缺失/异库读侧显式行为、零值桶可重算、滞后计算。
- [ ] 现有测试通过。

## Risks & Mitigations

- 重算增加 DB 压力（Med）：仅重算最近少量零值桶，限制上限。
- 回退 live 放大查询（Low）：仅 rollup 不可用/滞后时回退。