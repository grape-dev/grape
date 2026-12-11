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
