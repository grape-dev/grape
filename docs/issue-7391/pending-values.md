# Issue #7391 待决策数值（pending-values）

登记来源：PR #5257 第2轮架构守护 v3（B2 Gate 6 数值证据五源闸门 Critical）——
`cloud_worker._probe_sandbox_egress` 的沙箱出网探针重试次数与退避间隔原直接写死
`3` / `500`（无五源登记），且不属于既有配置迁移。按 PR #5228 / PR #5206 B2 整改
口径，取得实测数据前代码不写最终数值默认值：未配置（或非法配置）对应环境变量时
不启用该重试行为（fail-closed / 保守语义），保留可配置入口。

## 待决策数值

| 环境变量 / 常量 | 位置 | 未配置时行为 | 状态 | 需要的测量依据 |
|---|---|---|---|---|
| `CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS` | `src/domains/runtime/engine/cloud_worker.py` (`_sandbox_probe_attempts`) | `1`：单次探测，不重试 | `<undecided: 缺沙箱到业务 API 瞬态 5xx/429 恢复时延分布测量>` | 沙箱到业务 API `/api/health` 瞬态 5xx/429/连接重置的恢复时延分布与重试成功恢复率 |
| `CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS` | `src/domains/runtime/engine/cloud_worker.py` (`_sandbox_probe_backoff_ms`) | `0`：重试之间不 `sleep`（未配置重试时亦不使用） | `<undecided: 缺沙箱到业务 API 瞬态失败恢复时延与重试收益测量>` | 瞬态失败恢复时延与可接受建箱等待预算，用于确定退避基数 |

## 待测量项

- 沙箱出网探针失败的 HTTP 状态码/连接重置分布与恢复时间。
- 建箱阶段可接受的总探测等待时长与业务 API 抖动窗口。

在测量回填前，未配置对应环境变量即维持单次探测、零退避，不施加未验证数值。