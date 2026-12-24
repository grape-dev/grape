# Issue #7865 Spec — 前端慢接口治理（dashboard、obs 一期）

## 目标

治理数据与测试运维域一期 4 个前端慢接口，定位并消除慢调用根因，接口契约与响应字段保持不变，零 DDL/迁移。

范围：`/api/dashboard/{owner}/{repo}`、`/api/obs/overview`、`/api/obs/alerts`、`/api/obs/slo`。

## 根因与修复

| 接口 | 根因 | 修复 |
|------|------|------|
| dashboard | 单请求串行 40+ 次查询：5 个 agent_type 各自查最近事件、5 个 agent_type × 4 档共 20 次 `query_engines`、场景/技能/引擎等低变更元数据每次重查、事件指标 5 条 SQL | 最近事件与按类型事件合并为单个 `dashboard_recent_events_any` 原语；4 档引擎走 `query_engines_batch` 一次获取后按标签内存分发；场景/管线配置/技能显示名/引擎/host-webhook-push 元数据短 TTL（45s）进程缓存（加锁 LRU、失败降级）；`check_repo_access` 复用已取托管仓库行同时返回实际 repo_key 与角色，去掉重复 `managed_repos`/`find_repo_key` 查询；host detail/webhook/push 合并为 `dashboard_host_health_any` 单原语；事件指标 5 条标量 SQL 合成 1 条聚合 SQL；独立只读查询通过小并发池执行 |
| overview | `_fetch_tasks` 无时间窗全量拉 `agent_tasks`；`_fetch_usage` 把窗口内明细行拉回 Python 取数；三块取数串行 | `obs_overview_task_rows_any` 增加可选 `since` 窗口粗筛（含活跃 queued/dispatched）；`_fetch_usage` 改 SQL `SUM` + `GROUP BY`（模型、秒级时间桶、来源），保留秒级精度，精确窗口/分桶仍由 Python 归一兜底；tasks/usage/engines 三块走小并发池并行取数 |
| alerts | `obs_alerts` 单请求在 `firing_summary`/`list_events` 各解析一次可见范围（各自查 `visible_repo_keys` + `credential_ids_visible`）；WHERE 跨列 OR 阻挡索引；计数查询与规则列表重复取数 | 新增公开 `alert_scope`/`_scope_branches` 一次解析并拆成设备维/仓库维（互斥）两段独立谓词，路由只解析一次并透传；`firing_summary`/`list_events` 复用该结果，列表两段各取 limit 后内存合并去重截断；`list_events` 锁内只 execute、锁外 fetch；`list_rules` 与 `firing_summary` 计数加 10s 短 TTL 缓存（缓存键含完整 scope 分支参数，权限与可见范围不缓存） |
| slo | `list_summaries` 逐条 SLO 重复解析可见范围、逐条 `metric_rollup.series` 查询；分组仍按窗口拆多次查询 | 可见范围单次解析（`_scope_context` 统一 list/detail 路径，`repo_dims` 单一入口）；新增 `metric_rollup.series_multi` 单次 SQL 覆盖不同维度/窗口/指标组合，`list_summaries` 一次批量取回后内存分组，查询次数与 SLO 条数及窗口差异解耦；`compute` 支持注入预取 `rollup_data` |

## 验收

- 一期 4 接口给出前后对比根因证据（见 `docs/issue-7865/evidence.md`）：dashboard 冷缓存后台原语 40+→10、独立查询并发；overview/alerts/slo 消除无界扫描与重复 scope/逐条查询。
- 接口契约与既有测试不破坏；新增覆盖窗口过滤、批量事件取数、用量聚合与秒级精度、slo 查询次数解耦与跨窗口单次查询、alerts scope 单次解析、空可见范围降级、越权 404、rollup 回退、并发取数与缓存边界。
- 无 DDL/迁移。

## 二期/三期拆单清单

### 二期

| 接口 | 根因 | 修复措施 |
|------|------|---------|
| `GET /api/obs/tokens/engines` | `_fetch` 默认 `limit=20000` 把引擎 token 明细拉回 Python 分组 | 明细聚合下推 SQL `GROUP BY`（引擎/模型/时间桶），仅取窗口聚合结果；保留分页契约 |
| `GET /api/obs/tokens/tasks` | `_fetch` 拉全量明细到 Python，`issue_id` 补全按 500 分块循环查询 | token 聚合下推 SQL，issue_id 关联改为批量集合查询或单次 JOIN，移除 500 分块循环 |
| `GET /api/obs/runtimes/history` | 窗口内全部 `obs_runtime_samples` 行拉回 Python 分桶 | 时间桶聚合下推 SQL（或复用小时 rollup），Python 仅做时区归一与缺口填充 |

### 三期

| 接口 | 根因 | 修复措施 |
|------|------|---------|
| `GET /api/obs/plugin-calls` | 同一过滤集 5 次全表扫描 | 合并为单次聚合查询 + 必要维度索引评审（跨 mgmt 域表，另走 DDL 评估单） |
| `GET /api/obs/plugin-calls/summary` | 聚合查询后再全量扫明细并在 Python 分桶 | 摘要与分桶合并下推到单条 SQL，按时间桶直接返回 |
| `GET /api/obs/plugin-coverage` | registry 全表 + 引擎自报数据在 Python 构造覆盖矩阵 | 覆盖关系用 SQL 聚合（按插件/引擎分组）后在 Python 仅做展示整形；索引需求进 mgmt 域另单 |