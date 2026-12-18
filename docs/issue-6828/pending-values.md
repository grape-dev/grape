# Issue #6828 — Pending Numeric Values

B2 数值五源登记：以下常量已在代码就近注释标注五源（Spec / 实测 / 推导 / 默认 / 覆盖），
其中「实测」源标记为 `<undecided>`，待补充实测数据后定界。登记口径同 `docs/issue-6499/pending-values.md`
（先例：`_SKILL_SCOPE_MISMATCH_ALERT_MAX_KEYS`）。

## engine/service.py

| 常量 | 默认值 | 单位 | Spec 源 | 实测源 | 推导 | 覆盖 |
|------|--------|------|---------|--------|------|------|
| `_ENGINE_SCOPE_MISMATCH_ALERT_TTL` | 0 | seconds | 暂用值声明（去重窗口，防无界增长） | `<undecided: scope 不匹配告警在 1h 窗口内的去重命中率实测>` | 3600s TTL 覆盖单轮任务派发窗口 | `GRAPE_ENGINE_SCOPE_MISMATCH_ALERT_TTL`（env 可覆盖；默认 0=关闭去重，须显式设 >0 开启） |
| `_ENGINE_SCOPE_MISMATCH_ALERT_MAX_KEYS` | 512 | count (key cap) | 暂用值声明（容量上限回收） | `<undecided: 单进程常驻引擎数峰值测量>` | 512 keys 覆盖单进程常驻引擎数上限 | `GRAPE_ENGINE_SCOPE_MISMATCH_ALERT_MAX_KEYS`（env 可覆盖，默认 512） |

## 待办

- [ ] 对 `_ENGINE_SCOPE_MISMATCH_ALERT_TTL` 补充 scope 不匹配告警在 1h 窗口内的去重命中率实测
- [ ] 对 `_ENGINE_SCOPE_MISMATCH_ALERT_MAX_KEYS` 补充单进程常驻引擎数峰值测量
