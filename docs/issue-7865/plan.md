# Issue #7865 Plan — 查询收敛方案

## 变更文件

- `src/domains/runtime/public/__init__.py`
  - `obs_overview_task_rows_any(repo_keys, since="")`：可选时间窗粗筛，保留 queued/dispatched 活跃任务语义。
  - `recent_events_by_agent_types_any(repo_keys, agent_types, per_type_limit)`：单条 UNION ALL 子查询按类型各取最近 N 条。
  - `dashboard_recent_events_any(repo_keys, agent_types, per_type_limit, overall_limit)`：单条 SQL 同时返回全量最近事件与按类型最近事件。
  - `query_engines_batch(repo_key, username, user_id)`：一次原语调用获取 global/user/repo/local 四档引擎。
  - `event_dashboard_metrics`：5 条标量 SQL 合并为 1 条 SUM/CASE 聚合 SQL。
- `src/kernel/gsb/route_config.py`：登记新增 public 原语。
- `src/domains/mgmt/public/__init__.py`
  - `dashboard_host_health_any(repo_key)`：host detail/webhook 三态/推送凭据健康合并为单原语。
- `src/api/deps.py`
  - `check_repo_access` 返回命中的托管仓库行（repo_key/is_admin），供 dashboard 复用角色与实际 repo_key，避免重复查询。
- `src/domains/insight/routes/dashboard.py`
  - 最近事件与按类型事件改为单原语；4 档引擎改为批量原语；场景/管线配置/技能显示名/引擎/host 健康短 TTL（45s）缓存，缓存加锁并按时间淘汰（上限 512）。
  - 独立只读查询（事件+会话、场景配置+技能映射）使用小并发池；host/webhook/push 合并单原语。
- `src/domains/insight/observability/overview.py`
  - `_fetch_tasks` 传入窗口粗筛 `since`。
  - `_fetch_usage` 改 SQL `SUM` + `GROUP BY`（模型、秒级时间桶、来源），保留秒级精度，Python 侧仍做精确窗口与分桶。
  - tasks/usage/engines 三块取数走并发池。
- `src/domains/insight/observability/alerts.py` + `routes/observability.py`
  - 公开 `alert_scope`（内部 `_scope_branches`）单次解析可见范围并拆成设备维/仓库维互斥两段谓词。
  - 路由 `obs_alerts` 解析一次并透传给 `firing_summary`/`list_events`。
  - `list_events` 锁内只 execute、锁外 fetch；两段查询各取 limit 后内存合并去重、排序、截断。
  - `firing_summary` 锁外 fetch；`list_rules` 与 `firing_summary` 计数加 10s 短 TTL 缓存。
- `src/domains/insight/observability/slo.py` + `metric_rollup.py`
  - `list_summaries` 单次解析可见范围；`metric_rollup.series_multi` 单次 SQL 覆盖不同维度/窗口/指标，查询次数与 SLO 条数及窗口组合解耦；`compute` 支持注入预取序列。
  - `detail` 与 `list_summaries` 共用 `_scope_context` 与 `repo_dims`，移除重复分支与平行数组。

## 测试 seam

- 公开函数级：`obs_overview_task_rows_any`、`recent_events_by_agent_types_any`、`dashboard_recent_events_any`、`overview.build_overview`、`slo.list_summaries`/`repo_dims`、`alerts.alert_scope`/`firing_summary`、`obs_alerts` 路由。
- 新增 `tests/insight/test_issue_7865_slow_api_governance.py` 覆盖上述 seam。

## 风险

- 进程缓存仅覆盖低变更元数据且 45s TTL，失败不写缓存；权限与可见范围不缓存。
- 用量 SQL 聚合按秒级时间桶（不截断到分钟），精确窗口与跨时区归一仍由 Python 兜底。
- 并发池受限（overview 3 线程、dashboard 2 线程），不持 db_lock 做 Python 聚合。
- 本期零 DDL、零迁移、不触碰 `table_ownership.json`。