# Task: Issue #4336

- [ ] T1 db_registry：`domain_route()` 显式路由判定
- [ ] T2 owner_db：`OwnerDomainUnavailable` / `owner_available` / `require_owner` / `db_pair_strict`
- [ ] T3 metric_rollup：`rollup_available` / `latest_bucket` / `rollup_lag_minutes`
- [ ] T4 metric_rollup：`zero_activity_buckets` + `catch_up` 最近零值桶重算
- [ ] T5 metric_rollup：`series` / `overview_trends` 不可用显式 + stale 回退
- [ ] T6 overview：rollup 空/滞后回退 live（source 一致）
- [ ] T7 路由：`/api/obs/metrics/series` 与 admin 增加 source/available/lag 元数据
- [ ] T8 observability `__init__`：`obs_rollup_lag_minutes` / `obs_rollup_available` gauge
- [ ] T9 deploy/alerts.yml：`GrapeObsRollupLag` / `GrapeObsRollupUnavailable`
- [ ] T10 单测：同库/异库/DSN 缺失/零值重算/滞后/回退
- [ ] T11 回归测试 + 自审查 + 建 PR + A2A QA