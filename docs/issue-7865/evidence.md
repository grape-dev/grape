# Issue #7865 验收证据（一期 4 接口）

> 本地实测环境：Python 3.14.9，SQLite 测试库 `data/test_sessions.db`（`tests/conftest.py` 隔离库）。
> 24h faro 前后对比（p95、累计等待）依赖部署后真实流量复测，本文件不虚构线上数据，仅登记本地可复现实测项。

## 1. 调用次数与并发

| 接口 | 优化前（代码走查基线） | 优化后（本地实测 / 用例断言） |
|------|------------------------|--------------------------------|
| dashboard | 最近事件 6 次（1 全量 + 5 类型）、`query_engines` 20 次（5 类型 × 4 档）、场景/管线配置/技能映射每次重查、host/webhook/push 3 次、事件指标 5 条 SQL，合计约 40+ 次串行后台查询 | 冷缓存主路径后台原语 10 次（口径为**公开原语调用次数**，非内部 SQL 次数：`query_engines_batch` 内部 4 档 4 次查询、`dashboard_host_health_any` 内部 webhook/host/push 3 次读取，故实际 SQL 次数高于 10）：`check_repo_access`(1，含托管列表与实际 repo_key/角色复用) + `dashboard_recent_events_any`(1) + `agent_sessions_with_runtime`(1) + `get_scenes`(1) + `get_pipeline_config`(1) + `build_skill_display_map`(1) + `query_engines_batch`(1) + `dashboard_host_health_any`(1) + `event_dashboard_metrics`(1) + `pipeline_scene_advanced_options`(1)；另有条件回退读：`get_agent_type_enable` 对无会话行的 agent_type 各触发 1 次 `read_one_any`（最多 5 次，有会话行则不触发），无 repo 访问权时 `find_repo_key_in`（worker/api-key 通道）触发 1 次、未命中再由 `repo_key_in_candidates` 回退读 1 次；独立只读查询走小并发池；45s 内热缓存进一步跳过元数据/引擎/主机健康原语 |
| overview | `agent_tasks` 无窗口全量拉取、`obs_llm_usage` 明细拉回 Python、tasks/usage/engines 串行 | `obs_overview_task_rows_any` 下推 `since` 窗口粗筛；`_fetch_usage` SQL `SUM/GROUP BY`（模型+秒级桶+来源）；三块取数并发（单测断言各调用 1 次且不在主线程执行） |
| alerts | `firing_summary` 与 `list_events` 各解析一次 scope（2 次 `visible_repo_keys` + 2 次 `credential_ids_visible`）；跨列 OR；`list_events` 锁内 `fetchall` | `obs_alerts` 路由调用 `alert_scope` 一次（单测断言 1 次），两段互斥谓词复用；`firing_summary`/`list_events` 锁内只 execute、锁外 fetch；规则列表与 firing 计数 10s 短 TTL 缓存 |
| slo | `list_summaries` 逐条 SLO 解析可见范围并逐条 `metric_rollup.series`（查询数随 SLO 数 × 窗口组合增长） | 可见范围单次解析（单测断言 `visible_repo_keys` 1 次）；`metric_rollup.series_multi` 单次 SQL 覆盖不同窗口分组（单测用 30d/7d 混合 6 条 SLO 断言 `series_multi` 仅 1 次调用） |

## 2. EXPLAIN QUERY PLAN（本地 SQLite 测试库实测）

| 查询 | 实测计划 |
|------|----------|
| 最近事件 `events WHERE repo_key IN (...) ORDER BY seq DESC LIMIT 5` | `SEARCH events USING INDEX idx_events_repo_key (repo_key=?)` + `USE TEMP B-TREE FOR ORDER BY` |
| 按类型最近事件 `events WHERE repo_key IN (...) AND agent_type=? ... LIMIT 2` | `SEARCH events USING INDEX idx_events_repo_key (repo_key=?)` + `USE TEMP B-TREE FOR ORDER BY` |
| 用量聚合 `obs_llm_usage WHERE repo_key IN (?) AND created_at >= ? GROUP BY bk, model_key, source` | `SEARCH obs_llm_usage USING INDEX idx_obs_llm_repo (repo_key=? AND created_at>?)` + `USE TEMP B-TREE FOR GROUP BY` |
| 告警仓库维分支 `obs_alert_events WHERE level='user' AND repo_key IN (?) AND status='firing' ORDER BY last_seen_at DESC LIMIT 50` | `SEARCH obs_alert_events USING INDEX idx_obs_alert_status (status=?)` |
| SLO 批量序列 `obs_metric_rollup WHERE resolution IN (...) AND metric IN (...) AND dim_key IN (...) AND bucket_start BETWEEN ? AND ?` | `SEARCH obs_metric_rollup USING INDEX sqlite_autoindex_obs_metric_rollup_1 (resolution=? AND bucket_start>? AND bucket_start<?)` |

## 3. 回归测试

命令：`python3 -m pytest tests/insight/test_issue_7865_slow_api_governance.py -q`

结果：`13 passed`（覆盖窗口过滤、看板事件单查询、看板派生表别名守护、用量聚合与秒级精度、管理台 SLO repo 维、SLO 跨窗口单次批量查询、可见范围越权 404、空范围降级、rollup 回退、overview 并行取数、dashboard 缓存边界与线程安全、alerts scope 单次解析）。

## 4. 待部署后复测项

- 同口径 `faro.tracing.fetch` 24h p95 与累计等待时间前后对比（dashboard/overview/alerts/slo），目标：dashboard p95 ≤ 1s，overview p95 ≤ 3s，alerts/slo p95 ≤ 3s 且 >3s 占比 <5%，累计等待低于基线 25,634s。