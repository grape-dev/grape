# Issue #8538 待决策数值（pending-values）

原三项待决策数值已由需求方明确「0 不合理，相当于能力没做」，并在 PR #5370 评论
（comment id 215583626）留痕确认 15s（放宽自 ≤10s）及下列默认值，改为默认启用并
定稿到 `docs/issue-8538/numeric-basis.md`：

- 探针退避 `_PROBE_BACKOFF_DEFAULT_MS`：默认 500ms（env `CLOUD_WORKER_SANDBOX_PROBE_BACKOFF_MS` 覆写，全部候选共享 15s 探测预算，只累计实际探测耗时、建箱准备不计入）。
- 业务探针短负缓存 `_BUSINESS_PROBE_SHORT_NEGATIVE_TTL`：默认 5.0s（env `GRAPE_BUSINESS_API_PROBE_SHORT_NEGATIVE_TTL` 覆写，>0 生效）。
- WAF 重试等待 `CLOUDWAF_RETRY_SLEEP_SECONDS`：默认 4.0s（每次等待区间 `[2s, 4s]`，env 覆写，受剩余预算与平台超时期限封顶；WAF 重试预算 15s，wrapper 与执行器共享：wrapper 回传 `waf_retry_elapsed_ms` 由执行器扣减）。

已由 Issue 显式约束定值、不需待决策的数值：探针尝试上限 3（2 次重试）、每次候选探测
预算 15s（建箱准备耗时不计入，全部候选逐个尝试）、WAF 进程内重试上限 2 次与总预算 15s、静默窗口默认 600s（受 `max_exec_seconds`
约束，累计静默 `window + extend_cap`）；心跳 30s / 下限 10s / 上限 120s 沿用既有
`timeout_policy`。重试等待的抖动区间为 `[cap/2, cap]`（有下限 equal jitter，避免抽到近
0 秒继续撞流控），执行器与 wrapper 均按剩余平台超时预算直接封顶；最小重试剩余预算为派生值 `15s / (2 + 1)`，无独立数值常量。

## 待决策数值

（当前无待决策数值常量；原 WAF 看门狗余量与最小重试余量已移除，改为由显式 15s 预算与 2 次重试上限派生的剩余预算阈值，见 `numeric-basis.md`。）

## 待测量项

- 沙箱出网探针失败的 HTTP 状态码/连接重置分布与恢复时间（仅用于后续调优，不阻断默认值）。
- 建箱阶段可接受的总探测等待时长与业务 API 抖动窗口。
- WAF 重试安全余量与最小重试余量的实测调优依据（已改为派生规则，不再作为生产常量阻塞）。