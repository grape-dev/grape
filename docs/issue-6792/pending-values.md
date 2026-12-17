# Pending Values — Issue #6792

## _SUCCESS_METRIC_REFRESH_SEC

| 属性 | 值 |
|------|-----|
| 文件 | `src/domains/runtime/engine/no_progress_policy.py` |
| 变量 | `_SUCCESS_METRIC_REFRESH_SEC` |
| 代码默认 | `300.0` (秒) |
| 环境变量 | `GRAPE_SUCCESS_METRIC_REFRESH_SEC` |
| 配置文件 | 未接入 |
| CLI flag | 未接入 |
| 运行时覆盖 | 未接入 |

### undecided

需要 `agent_tasks` 聚合耗时 P50/P95 分布 + Gauge 时效容忍度测量，
才能确定 300s 刷新间隔是否合理。测量前保留默认值。
