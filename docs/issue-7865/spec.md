# Issue #7865 Spec — 前端慢接口治理（dashboard、obs 一期）

## 目标

治理数据与测试运维域一期 4 个前端慢接口，定位并消除慢调用根因，接口契约与响应字段保持不变，零 DDL/迁移。

范围：`/api/dashboard/{owner}/{repo}`、`/api/obs/overview`、`/api/obs/alerts`、`/api/obs/slo`。

## 根因与修复

| 接口 | 根因 | 修复 |
|------|------|------|
| dashboard | 单请求串行 40+ 次查询：5 个 agent_type 各自查最近事件、5 个 agent_type × 4 档共 20 次 `query_engines`、场景/技能/引擎等低变更元数据每次重查、事件指标 5 条 SQL | 最近事件合并为单条 UNION ALL 子查询原语 `recent_events_by_agent_types_any`；4 档引擎各查一次后按标签在内存分发；场景/管线配置/技能显示名/引擎/host-webhook-push 元数据短 TTL（45s）进程缓存，失败降级；host detail 单请求只读一次；`event_dashboard_metrics` 5 条标量 SQL 合成 1 条聚合 SQL |
| overview | `_fetch_tasks` 无时间窗全量拉 `agent_tasks`；`_fetch_usage` 把窗口内明细行拉回 Python 取数 | `obs_overview_task_rows_any` 增加可选 `since` 窗口粗筛（含活跃 queued/dispatched）；`_fetch_usage` 改 SQL `SUM` + `GROUP BY`（模型、秒级时间桶、来源），保留秒级精度，精确窗口/分桶仍由 Python 归一兜底 |
| alerts | `obs_alerts` 单请求在 `firing_summary`/`list_events` 各解析一次可见范围（各自查 `visible_repo_keys` + `credential_ids_visible`）；WHERE 跨列 OR 阻挡索引 | 新增 `_scope_branches` 一次解析并拆成设备维/仓库维（互斥）两段独立谓词，路由只解析一次并透传；`firing_summary`/`list_events` 复用该结果，列表两段各取 limit 后内存合并去重截断 |
| slo | `list_summaries` 逐条 SLO 重复解析可见范围、逐条 `metric_rollup.series` 查询 | 可见范围单次解析；按（维度、窗口）分组一次性批量取 rollup 序列后内存分组，查询次数与 SLO 条数解耦；`compute` 支持注入预取 `rollup_data` |

## 验收

- 一期 4 接口给出前后对比根因证据；dashboard 单请求原语调用降至 ≤10；overview/alerts/slo 消除无界扫描与重复 scope/逐条查询。
- 接口契约与既有测试不破坏；新增覆盖窗口过滤、批量事件取数、用量聚合、slo 查询次数解耦、alerts scope 单次解析。
- 无 DDL/迁移；二期拆单：`/api/obs/tokens/engines`、`/api/obs/tokens/tasks`、`/api/obs/runtimes/history`；三期拆单：`/api/obs/plugin-calls`、`/api/obs/plugin-calls/summary`、`/api/obs/plugin-coverage`。