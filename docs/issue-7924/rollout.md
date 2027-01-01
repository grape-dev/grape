# Issue #7924 发布与迁移清单

## 目标
- 上线 `GET /api/issues/{owner}/{repo}/loop-stats` 与仓库列表 `per_page=0` 阈值护栏。
- 外部全量轮询客户端迁移到 `/loop-stats` 或分页/状态过滤。

## 发布前检查
1. 配置 `ISSUES_DEFAULT_PER_PAGE`（保持默认 20，不要置 0）与 `ISSUES_FULL_LIST_MAX_ROWS`（必填；未配置时 `per_page=0` 全量请求 fail-closed 返回 503 `FULL_LIST_GUARD_UNAVAILABLE`；候选值依据见 `docs/issue-7924/pending-values.md`，待实测后定值）。
2. 确认指标可采集：
   - `grape_runtime_issues_loop_stats_requests_total{result}`
   - `grape_runtime_issues_loop_stats_duration_seconds{result}`
   - `grape_runtime_issues_loop_stats_response_bytes`
   - `grape_runtime_issues_per_page_zero_requests_total{outcome}`
3. 压测入口复核：`python3 scripts/bench_issue_7924_loop_stats.py --duration 1800`，确认 loop-stats 顺序/50 并发 soak p95 < 100ms、响应 < 10KB、同机其他需求读接口 p95 < 500ms、30 分钟无 5xx / `db_lock acquire timeout`、探针未读取 events/附件/PR 订阅查询且指标实际递增（脚本输出 gate 全 true）。
4. 确认 metrics 实际递增证据：`tests/runtime/test_issue_7924_loop_stats.py` 端到端 HTTP 用例断言 loop-stats 请求量/耗时分位/响应字节与 `per_page=0` blocked/allowed/error 计数递增；benchmark probe 输出同样校验递增。

## 外部全量轮询客户端迁移窗口
1. 发布当日统计 `per_page_zero_requests_total{outcome="allowed"}` 与 access log 中 `per_page=0` 调用来源。
2. 对每个未迁移调用方发出迁移通知：改用 `GET /api/issues/{owner}/{repo}/loop-stats`；需要卡片列表时使用 `per_page=100&page=1` 分页，或用 `status`/`statuses` 收窄。
3. 建议迁移窗口 14 天，每日核对未迁移调用方数量；命中上限的调用已返回 400 `FULL_LIST_TOO_LARGE`，计数见 `outcome="blocked"`。
4. 迁移窗口由发布负责人按实际未迁移调用方数量确认结束；窗口期如需延长，以监控数据为准并记录原因。

## 发布后观察与回滚
- 观察 7 天：`loop-stats` 请求量/耗时/响应大小、`per_page_zero_requests_total` 的 allowed/blocked/error、5xx 与 `db_lock` 告警。
- 回滚：调高 `ISSUES_FULL_LIST_MAX_ROWS` 可临时放宽全量护栏；如需回退应用版本，按既有发布回滚流程执行；Dashboard 失败时展示空统计并保留重试入口，不影响列表主流程。
