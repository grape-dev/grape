# Plan: Issue #4336

## 根因与收口

唯一根因：读侧在跨域进程（无 `GRAPE_DSN_INSIGHT`）上静默回落到进程库，读到空 rollup；
写侧在 insight 属主库持续落桶。

## 改动设计

### 1. `src/kernel/db_registry.py`

新增 `domain_route(domain) -> "owner" | "process" | "unavailable"`（纯判定，不建连接）：

- 有该域 DSN 且 lib 模式 → `owner`；
- 目标域 == 当前进程域，或单库/共库（`GRAPE_<DOMAIN>_DB_NAME == DEVOPS_DB_NAME`，或两者都未配置）
  → `process`；
- 跨域且无 DSN / 期望库名与进程库名不同 → `unavailable`。

### 2. `src/kernel/owner_db.py`

新增 `OwnerDomainUnavailable`、`owner_available(domain)`、`require_owner(domain)`、
`db_pair_strict(domain)`：
不可解析（或 owner 连接临时不可用）时抛显式异常，供读路径决定降级，而不是静默串库。

### 3. `metric_rollup.py`

- `rollup_available()`、`latest_bucket()`、`rollup_lag_minutes()`、`rollup_status()`。
- `series()` / `overview_trends()` 读前判定可用性：不可用 → error 日志 + 空序列/`None`；
  `overview_trends()` 增加「末端桶滞后 > 阈值 → `None`（回退 live）」判定。
- `catch_up()`：
  - 新增 `zero_activity_buckets()`：最近窗口内 task/token 指标全 0 的桶；
  - 每 tick 重算最近 `max_recompute_minutes` 个零值桶（计入 `minute_recomputed`，
    不改变既有 `minute_done` 语义），小时桶同理少量；
  - stats 增加 `minute_recomputed` / `hour_recomputed` / `lag_minutes`。

### 4. `overview.py`

`overview_trends()` 不可用/滞后返回 `None`，`build_overview` 现有分支自然回退 live，
`charts.source` 保持与数据一致。

### 5. `/api/obs/metrics/series` + admin

响应增加 `source` / `available` / `rollup_lag_minutes`，读不到时显式标记，不伪装成正常空序列。

### 6. `/metrics` + 告警

- `src/domains/insight/observability/__init__.py` 新增 `obs_rollup_lag_minutes` 与
  `obs_rollup_available` gauge，`on_metrics_scrape()` 刷新。
- `deploy/alerts.yml` 新增 `GrapeObsRollupLag`（>10m）与 `GrapeObsRollupUnavailable`。

## 测试

- `tests/insight/test_obs_metric_rollup.py`：滞后计算、零值桶重算、rollup stale 回退 live、
  不可用显式行为、series 路由元数据。
- `tests/kernel/test_owner_db.py`：同库解析、异库缺 DSN 抛显式异常。
- 运行：`pytest tests/insight/test_obs_metric_rollup.py tests/kernel/test_owner_db.py`
  以及相关 overview/SLO 回归。