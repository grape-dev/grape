# Issue #8280 — Pending values（待决策数值）

以下分支守卫 PR 查询容错默认值缺少五源依据，均为待决策占位、非最终策略值，可由对应环境变量覆盖；取得实测数据后回填。

| 环境变量 / 常量 | 位置 | 当前默认 | 状态 | 需要的测量依据 |
|---|---|---|---|---|
| `BRANCH_GUARD_PR_QUERY_TIMEOUT_SECONDS` | `src/domains/runtime/engine/branch_guard_deps.py` | 30s | `<undecided: 缺 pulls list 延迟分布与推送时延预算实测>` | 采集服务端 `pulls list` 延迟 P50/P95/P99 与 pre-push 可接受耗时预算 |
| `BRANCH_GUARD_PR_QUERY_RETRIES` | `src/domains/runtime/engine/branch_guard_deps.py` | 1 | `<undecided: 缺上游超时分布与可接受附加推送时延实测>` | 统计超时频率与重试成功恢复率，评估附加推送延迟 |
| `BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS` | `src/domains/runtime/engine/branch_guard_deps.py` | 0.5s | `<undecided: 缺上游故障恢复时间与重试退避预算实测>` | 测量上游故障恢复时间与重试退避时延预算 |
| `BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS` | `src/domains/runtime/engine/branch_guard_deps.py` | 15s | `<undecided: 缺 PR 状态变更频率与陈旧容忍度实测>` | 统计分支 PR 状态更新频率与可接受陈旧窗口 |
| `PR_QUERY_CACHE_STALE_FACTOR` | `src/domains/runtime/engine/branch_guard.py` | 2 | `<undecided: 缺陈旧结果容忍度实测>` | 结合缓存命中率与陈旧回退分布确定最大陈旧倍数 |

取得测量数据前保留可配置入口与待决策登记；不将上述默认值视为最终策略值。
