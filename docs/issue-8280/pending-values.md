# Issue #8280 — Pending values（待决策数值）

以下分支守卫 PR 查询容错参数缺少五源依据。按 PR #5206 B2 整改口径，取得实测数据前
代码不写任何数值默认值：未配置（或非法配置）对应环境变量即**不启用该特性**，以保守语义
替代未验证的默认值。取得测量数据后先回填本表，再移除 `<undecided>` 占位并把策略值写入代码。

| 环境变量 / 常量 | 位置 | 未配置时行为 | 状态 | 需要的测量依据 |
|---|---|---|---|---|
| `BRANCH_GUARD_PR_QUERY_TIMEOUT_SECONDS` | `src/domains/runtime/engine/branch_guard_deps.py::pr_query_timeout` | `None`：不施加子进程/API 超时（`subprocess.run(timeout=None)`，仅靠 CLI/客户端自身行为） | `<undecided: 缺 pulls list 延迟分布与推送时延预算实测>` | 采集服务端 `pulls list` 延迟 P50/P95/P99 与 pre-push 可接受耗时预算 |
| `BRANCH_GUARD_PR_QUERY_RETRIES` | `src/domains/runtime/engine/branch_guard_deps.py::pr_query_retries` | `0`：不重试（单次尝试） | `<undecided: 缺上游超时分布与可接受附加推送时延实测>` | 统计超时频率与重试成功恢复率，评估附加推送延迟 |
| `BRANCH_GUARD_PR_QUERY_BACKOFF_SECONDS` | `src/domains/runtime/engine/branch_guard_deps.py::pr_query_backoff` | `None`：重试之间不 `sleep`（且默认不重试时不使用） | `<undecided: 缺上游故障恢复时间与重试退避预算实测>` | 测量上游故障恢复时间与重试退避时延预算 |
| `BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS` | `src/domains/runtime/engine/branch_guard_deps.py::pr_query_cache_ttl` | `None`：PR 查询缓存禁用（不读不写） | `<undecided: 缺 PR 状态变更频率与陈旧容忍度实测>` | 统计分支 PR 状态更新频率与可接受陈旧窗口 |
| `BRANCH_GUARD_PR_QUERY_STALE_TTL_SECONDS` | `src/domains/runtime/engine/branch_guard_deps.py::pr_query_cache_stale_ttl` | `None`：陈旧缓存回退禁用（仅新鲜缓存命中可用） | `<undecided: 缺陈旧结果容忍度实测>` | 结合缓存命中率与陈旧回退分布确定陈旧结果最大可复用窗口 |
| `BRANCH_GUARD_PR_QUERY_CACHE_MAX_ENTRIES` | `src/domains/runtime/engine/branch_guard_deps.py::pr_query_cache_max_entries` | `None`：不设缓存条目上限，仅靠 `BRANCH_GUARD_PR_QUERY_CACHE_TTL_SECONDS` / 陈旧窗口 prune 淘汰（且请求结束清缓存语义不变） | `<undecided: 缺缓存工作集规模、常驻内存占用与条目上限淘汰命中率影响实测>` | 采集单进程并发 PR 查询的工作集条目数、每条缓存内存占用，以及不同上限下的命中率/淘汰率与内存增幅 |

原 `PR_QUERY_CACHE_MAX_ENTRIES = 512` 硬编码上限已移除，改为上述显式配置；未配置时
不施加条目上限（仅 TTL/陈旧窗口淘汰）。`VcsApiClient.list_prs(timeout=...)` 的默认值
已移除：未显式传参（或传 `None`）时直接调用既有 `self._request("GET", path)`，沿用
`_request` 存量默认超时（30s，非本 PR 新增数值）；显式传入则传递该值。

原 `PR_QUERY_CACHE_STALE_FACTOR`（陈旧倍数系数）已移除，不再以隐式倍数放大缓存窗口；
陈旧回退窗口改由 `BRANCH_GUARD_PR_QUERY_STALE_TTL_SECONDS` 显式配置。

取得测量数据前保留可配置入口与待决策登记；不将上述占位语义视为最终策略值。