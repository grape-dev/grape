# Issue #7865 Plan — 查询收敛方案

## 变更文件

- `src/domains/runtime/public/__init__.py`
  - `obs_overview_task_rows_any(repo_keys, since="")`：可选时间窗粗筛，保留 queued/dispatched 活跃任务语义。
  - 新增 `recent_events_by_agent_types_any(repo_keys, agent_types, per_type_limit)`：单条 UNION ALL 子查询按类型各取最近 N 条。
  - `event_dashboard_metrics`：5 条标量 SQL 合并为 1 条 SUM/CASE 聚合 SQL。
- `src/kernel/gsb/route_config.py`：登记新增 public 原语。
- `src/domains/insight/routes/dashboard.py`
  - 最近事件 6 次查询收敛为 2 次（全局最近 + 按类型最近）。
  - 引擎查询 20 次收敛为 4 次（每档一次）后按标签在内存分发。
  - 场景/管线配置/技能显示名/引擎/webhook 三态/推送凭据健康短 TTL 进程缓存（45s）。
  - host detail 单请求只读一次并复用。
- `src/domains/insight/observability/overview.py`
  - `_fetch_tasks` 传入窗口粗筛 `since`。
  - `_fetch_usage` 改 SQL `SUM` + `GROUP BY`（模型、秒级时间桶、来源），保留秒级精度，Python 侧仍做精确窗口与分桶。
- `src/domains/insight/observability/alerts.py` + `routes/observability.py`
  - `_scope_branches` 单次解析可见范围并拆成设备维/仓库维互斥两段谓词。
  - 路由 `obs_alerts` 解析一次并透传给 `firing_summary`/`list_events`。
  - `list_events` 两段查询各取 limit 后内存合并去重、排序、截断。
- `src/domains/insight/observability/slo.py`
  - `list_summaries` 单次解析可见范围；分组批量下拉 rollup 序列；`compute` 支持注入预取序列。
  - `detail` 可见范围单次解析。

## 测试 seam

- 公开函数级：`obs_overview_task_rows_any`、`recent_events_by_agent_types_any`、`overview.build_overview`、`slo.list_summaries`、`obs_alerts` 路由。
- 新增 `tests/insight/test_issue_7865_slow_api_governance.py` 覆盖上述 seam。

## 风险

- 进程缓存仅覆盖低变更元数据且 45s TTL，失败不写缓存；权限与可见范围不缓存。
- 用量 SQL 聚合按秒级时间桶（不截断到分钟），精确窗口与跨时区归一仍由 Python 兜底。
- 本期零 DDL、零迁移、不触碰 `table_ownership.json`。