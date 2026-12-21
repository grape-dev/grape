# 组织仓库分析状态的三个判定窗口

组织仓库地图把分析显示成「分析中 / 已就绪 / 失败」，其中「分析中」的边界由三个
窗口决定，三者都可被环境变量覆盖：

| 常量 | 环境变量 | 默认值 | 覆盖的场景 |
|---|---|---|---|
| `ANALYSIS_DISPATCH_GRACE_SECONDS` | `GRAPE_ANALYSIS_DISPATCH_GRACE_SECONDS` | 60s | 触发后到执行行/首条消息出现的派发时延 |
| `ANALYSIS_HEARTBEAT_STALE_SECONDS` | `GRAPE_ANALYSIS_HEARTBEAT_STALE_SECONDS` | 480s | 消息静默上限；超过即视为执行已死 |
| `ANALYSIS_QUEUE_GRACE_SECONDS` | `GRAPE_ANALYSIS_QUEUE_GRACE_SECONDS` | 60s（= 派发宽限，`<undecided>`） | 排队宽限：尚无执行记录时的等待上限，超过才判停滞 |

## 实测依据

样本：本地四进程部署（MySQL 三库 + server/event/worker/insight），
2026-12-16 由 `python scripts/measure_analysis_windows.py` 读出（按 seq 分批读，
报告页数与跳过行数）：

| 指标 | n | P50 | P95 | P99 | max |
|---|---|---|---|---|---|
| 派发 → 首条消息（秒） | 5 | 2.4 | 3.8 | — | 3.8 |
| 消息间隔（秒） | 1508 | 1.4 | 15.0 | 15.1 | 15.2 |
| 单步耗时（秒） | 355 | 6.5 | 35.8 | 97.1 | 210.1 |

取值口径：

- 派发宽限 60s ≈ 15 × 实测 P95（3.8s），覆盖冷启动/排队时的调度抖动；
- 心跳静默 480s ≈ 2.3 × 实测单步耗时 max（210.1s）。消息是事件驱动的，一次不间断
  的长工具调用在 step 期间不产生消息，窗口必须大于单步上限；480s 同时覆盖消息间隔
  max（15.2s）的 8 倍余量。
- 排队宽限 `<undecided: 需要入队→首次执行分布（P95/max 与合法长排队上界）>`：
  在测到该分布前不写最终值，默认回落到已实测的派发宽限（60s）；部署可按队列负载用
  `GRAPE_ANALYSIS_QUEUE_GRACE_SECONDS` 覆盖。补测后按派发宽限同一口径（≥ 15×P95）
  固化并同步本表。

样本量小且来自单机部署：换机型、换 worker 心跳间隔或调度器批量派发后应重跑
`scripts/measure_analysis_windows.py`，按同一口径（宽限 ≥ 15×P95，静默 ≥ 2×单步
max）更新默认值，并同步本表；排队宽限仍是 `<undecided>`，补「入队→首次执行」分布
后再固化。

## 关联实现

- `src/domains/mgmt/org_repo_map.py`：常量、`_age_seconds`、`_display_ai_meta`
- 读路径只做展示映射，不写台账；探测失败（引擎/执行台账）记为未知并置
  `*_probe_degraded`，不落 failed。
