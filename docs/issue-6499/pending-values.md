# Issue #6499 / #6506 / #6536 — Pending Numeric Values

B2 数值五源登记：以下常量已在代码就近注释标注五源（Spec / 实测 / 推导 / 默认 / 覆盖），
其中「实测」源标记为 `<undecided>`，待补充实测数据后定界。

## prompt_builder.py

| 常量 | 默认值 | 单位 | Spec 源 | 实测源 | 推导 | 覆盖 |
|------|--------|------|---------|--------|------|------|
| `_BUSINESS_PROBE_DEFAULT_STARTUP_TTL` | 0.0 | seconds | 暂用值声明（任务期复用窗口，需覆盖典型任务生命周期） | `<undecided: 启动采样结果在任务期内的有效时长实测>` | 600s 覆盖多数任务执行窗口（10min），过期重探测代价低 | `GRAPE_BUSINESS_API_PROBE_STARTUP_TTL`（env 可覆盖；默认 0.0=关闭，须显式设 >0 开启） |

## repogit.py

| 常量 | 默认值 | 单位 | Spec 源 | 实测源 | 推导 | 覆盖 |
|------|--------|------|---------|--------|------|------|
| `DEFAULT_GIT_CLONE_TIMEOUT_RETRIES` | 0 | count | 暂用值声明（有界退避策略参数，需在总预算内收敛） | `<undecided: clone 超时恢复率与最优重试次数实测>` | 2 次重试保守覆盖网络抖动恢复窗口 | `GRAPE_GIT_CLONE_TIMEOUT_RETRIES`（env 可覆盖；默认 0=禁用，须显式设 >0 开启） |
| `GIT_CLONE_TIMEOUT_RETRY_FACTOR` | 1.5 | multiplier | 同上 | 同上 | 1.5x 逐次上调窗口，渐进扩窗 | 无 |
| `GIT_CLONE_MIN_ATTEMPT_BUDGET` | 1.0 | seconds | 同上 | 同上 | 1.0s 预算下限，避免残余预算发起无意义尝试 | 无 |

## git_limits.py / no_progress_policy.py

| 常量 | 默认值 | 单位 | Spec 源 | 实测源 | 推导 | 覆盖 |
|------|--------|------|---------|--------|------|------|
| `DEFAULT_GIT_CLONE_TIMEOUT` | 600.0 | seconds | 暂用值声明（提出方：平台运维；依据为近 7 天 29 次 `repo_base_timeout` / 20 次 `GIT_FETCH_TIMEOUT` 的症状频次，非耗时分布） | `<undecided: 大仓 repo_base clone/fetch 耗时分布 p95/p99>` | 不作独立推导；生效窗口仍由 `min(configured, 阈值 - 余量)` 收紧 | `GRAPE_GIT_CLONE_TIMEOUT`（env 可覆盖，引擎建树与沙箱后端建箱共用 `resolve_clone_timeout()`） |
| `GIT_CLONE_WATCHDOG_MARGIN` | 30.0 | seconds | 暂用值声明（policy bound：前置步骤先于看门狗失败） | `<undecided: 看门狗与 clone/fetch 失败时序的实测余量>` | 只保证「拉取失败」先于「无进展判死」落库 | `GRAPE_GIT_CLONE_WATCHDOG_MARGIN`（env 可覆盖，脏值回落 30） |
| `DEFAULT_NO_PROGRESS_TIMEOUT_SEC`（`no_progress_policy.py`，分档表的基础值） | 660.0 | seconds | 暂用值声明（最小可行值其实是 `600 + 30 = 630`：`630 − 30 = 600` 恰好等于 clone 窗口；取 660 = 600 + 2×30 是为让 `阈值 − 余量` 严格大于窗口、留一档余量给 env 微调） | `<undecided: 长命令静默分布与假死恢复率实测>` | 无自动同步：改 clone 窗口或余量时须同步复核本值（唯一机检是 `test_issue_5006` 的窗口先于阈值断言）；派生上限随之移动（reasoning 豁免 3× = 1980s、工具在飞 4× = 2640s） | `RUNTIME_NO_PROGRESS_TIMEOUT` / 配置链 `no_progress_timeout_sec`（per_skill/per_repo/任务 env 可覆盖） |

## event_pipeline.py

| 常量 | 默认值 | 单位 | Spec 源 | 实测源 | 推导 | 覆盖 |
|------|--------|------|---------|--------|------|------|
| `_SKILL_SCOPE_MISMATCH_ALERT_TTL` | 0 | seconds | 暂用值声明（去重窗口，防无界增长） | `<undecided: scope 不匹配告警在 1h 窗口内的去重命中率实测>` | 3600s TTL 覆盖单轮任务派发窗口 | `GRAPE_SKILL_SCOPE_MISMATCH_ALERT_TTL`（env 可覆盖；默认 0=关闭去重，须显式设 >0 开启） |
| `_SKILL_SCOPE_MISMATCH_ALERT_MAX_KEYS` | 512 | count (key cap) | 暂用值声明（容量上限回收） | `<undecided: 单进程常驻场景数峰值测量>` | 512 keys 覆盖单进程常驻场景数上限 | 无 |

## 待办

- [ ] 对 `_BUSINESS_PROBE_DEFAULT_STARTUP_TTL` 补充启动采样结果在任务期内的有效时长实测
- [ ] 对 `DEFAULT_GIT_CLONE_TIMEOUT_RETRIES` 补充 clone 超时恢复率与最优重试次数实测
- [ ] 对 `GIT_CLONE_TIMEOUT_RETRY_FACTOR` 同上（联合调优）
- [ ] 对 `GIT_CLONE_MIN_ATTEMPT_BUDGET` 同上（联合调优）
- [ ] 对 `_SKILL_SCOPE_MISMATCH_ALERT_TTL` 补充 scope 不匹配告警在 1h 窗口内的去重命中率实测
- [ ] 对 `_SKILL_SCOPE_MISMATCH_ALERT_MAX_KEYS` 补充单进程常驻场景数峰值测量
- [ ] 对 `DEFAULT_GIT_CLONE_TIMEOUT` 补大仓 repo_base clone/fetch 耗时分布（p95/p99）
- [ ] 对 `GIT_CLONE_WATCHDOG_MARGIN` 补看门狗与 clone/fetch 失败时序的实测余量
- [ ] 对 `DEFAULT_NO_PROGRESS_TIMEOUT_SEC` 补长命令静默分布与假死恢复率实测
- [ ] 核 `DEFAULT_GIT_CLONE_TIMEOUT` 与 `GRAPE_GIT_CLONE_TIMEOUT_RETRIES>0` 的相互作用：单次 600s 会吃穿 `阈值 - 余量` 的 630s 预算，第二跳只剩残窗（<undecided: 开启重试的 host 上首跳窗口应压到 budget/1.5 量级>）
