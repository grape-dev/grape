# Issue #7391 待决策数值（pending-values）

登记来源：PR #5257 第2轮架构守护 v3（B2 Gate 6 数值证据五源闸门 Critical）——
`cloud_worker._probe_sandbox_egress` 的沙箱出网探针重试次数与退避间隔原直接写死
`3` / `500`（无五源登记），且不属于既有配置迁移。按 PR #5228 / PR #5206 B2 整改
口径，取得实测数据前代码不写最终数值默认值；未配置（或非法配置）对应环境变量时
不启用该重试行为（fail-closed / 保守语义），保留可配置入口。

Issue #8538 已按显式需求约束确定「单类最多 2 次重试 / 总预算 ≤15s」，相关数值台账
迁至 `docs/issue-8538/numeric-basis.md`；其中三项待决策数值已由需求方确认默认启用并
定稿（探针退避 500ms、业务探针短负缓存 5s、WAF 重试等待 4s/预算 15s；15s（放宽自
≤10s）及上述默认值已由需求方 2026-12-30 在 PR #5370 评论 comment id 215583626 留痕
确认，wrapper 与执行器共享同一预算）。

## 待决策数值

| 环境变量 / 常量 | 位置 | 未配置时行为 | 状态 | 需要的测量依据 |
|---|---|---|---|---|
| `CLOUD_WORKER_SANDBOX_PROBE_ATTEMPTS` | `src/domains/runtime/engine/cloud_worker.py` (`_sandbox_probe_attempts`) | `3`（2 次重试，封顶 3） | 显式需求约束，见 `docs/issue-8538/numeric-basis.md` | Issue #8538 单类最多 2 次重试 / 验收至少重试 2 次 |
| `CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS` | `src/domains/runtime/engine/cloud_worker.py` (`_sandbox_probe_backoff_ms`) | `500`（500ms 起始指数退避，受剩余预算封顶） | 需求方确认默认启用，见 `docs/issue-8538/numeric-basis.md` | Issue 只写「短退避」；既有基线 500ms |

## 待测量项

- 沙箱出网探针失败的 HTTP 状态码/连接重置分布与恢复时间（仅用于后续调优，不阻断默认值）。
- 建箱阶段可接受的总探测等待时长与业务 API 抖动窗口。
- 业务 API 探针短负缓存时长与 WAF 重试退避节奏（见 `docs/issue-8538/numeric-basis.md`；WAF 等待已按防流控定为 4s、总预算 15s，并受平台超时剩余预算封顶）。
