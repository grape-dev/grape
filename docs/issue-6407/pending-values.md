# Issue #6407 — Pending Numeric Values

B2 数值五源登记：以下常量已在代码就近注释标注五源（Spec / 实测 / 推导 / 默认 / 覆盖），
其中「实测」源标记为 `<undecided>`，待补充实测数据后定界。

## a2a_dispatch_rate_limit.py

| 常量 | 默认值 | 单位 | Spec 源 | 实测源 | 推导 | 覆盖 |
|------|--------|------|---------|--------|------|------|
| `DEFAULT_MAX_PER_WINDOW` | 50 | count | #6407 spec 观测：308 派发 21 取消 (~6.8%) | `<undecided: 单轮突发派发峰值命中数实测>` | 按 spec 突发背景取保守上限，使 6.8% 取消率趋零 | `A2A_DISPATCH_MAX_PER_WINDOW` |
| `DEFAULT_WINDOW_SEC` | 60.0 | seconds | #6407 spec 观测：取消集中在单轮突发窗口内 | `<undecided: 突发在窗口内到达率实测>` | 60 秒覆盖典型单轮突发持续时间 | `A2A_DISPATCH_WINDOW_SEC` |
| `DEFAULT_BATCH_INTERVAL_MS` | 500 | milliseconds | #6407 spec 观测：超限派发需延后续投 | `<undecided: 下游可接受续投速率实测>` | 500ms 保守续投间隔，避免再次触发取消 | `A2A_DISPATCH_BATCH_INTERVAL_MS` |
| `_DEFAULT_MAX_WINDOWS` | 4096 | count (key cap) | CS4-22：长驻进程键组合无上界 → 内存泄漏 | `<undecided: 单进程常驻 (repo,issue,agent) 键基数峰值测量>` | 与仓内既有 4096 档位一致（pr_resync / 6045 / 6048），暂作临时工作值 | `A2A_DISPATCH_MAX_WINDOWS` |

## a2a_skip_nodes.py

| 常量 | 默认值 | 单位 | Spec 源 | 实测源 | 推导 | 覆盖 |
|------|--------|------|---------|--------|------|------|
| `_TERMINAL_SCAN_PAGE` | 500 | count (page size) | #6455：固定 LIMIT 截断导致误算 | `<undecided: 单轮终态事件规模实测以调优页大小>` | 分页页大小（非截断上界），循环读取全量 | 无（内部分页参数） |

## 待办

- [ ] 对 `DEFAULT_MAX_PER_WINDOW` 补充单轮突发派发峰值命中数实测
- [ ] 对 `DEFAULT_WINDOW_SEC` 补充突发在窗口内到达率实测
- [ ] 对 `DEFAULT_BATCH_INTERVAL_MS` 补充下游可接受续投速率实测
- [ ] 对 `_TERMINAL_SCAN_PAGE` 补充单轮终态事件规模实测以调优页大小
- [ ] 对 `_DEFAULT_MAX_WINDOWS` 补充单进程常驻 (repo,issue,agent) 键基数峰值测量
