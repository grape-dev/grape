# Spec: Issue #6407 — A2A 出站派发批量准入限流与取消回滚

## Objective
A2A 批量交办在单轮数百次突发扇出时，下游会取消部分 dispatch（实测 308 次中 21 次，
约 6.8%）。派发侧缺少准入限流与取消收敛，导致「派发侧成功、下游无任务」的半创建任务。

## Scope
- 出站准入：按 `(repo_key, issue_id, target_agent)` 的进程内滑动窗口上限 + 批间隔。
- 超限不丢单：复用持久 queued 通道，事件原地转 queued，由巡检按批间隔续投。
- 下游取消 `task_cancelled` / `dispatch is cancelled` → 事件收敛 `cancelled` + `retryable`
  + 建议重派命令，不落 failed、不产生半创建任务。
- 返回体汇总 `dispatched/queued/cancelled/failed` 与逐条 `seq + reason`；事件驱动路径
  在 listener 前返回，`cancelled` 终态以事件 `seq` 状态为准（即时汇总恒 0）。
- 观测：限流命中、取消收敛指标。

## 配置
| 环境变量 | 默认 | 语义 |
|---|---|---|
| `A2A_DISPATCH_MAX_PER_WINDOW` | 50 | 窗口内派发上限 |
| `A2A_DISPATCH_WINDOW_SEC` | 60 | 滑动窗口秒数 |
| `A2A_DISPATCH_BATCH_INTERVAL_MS` | 500 | 批间隔（超限首次延后 / 续投最小间隔） |

## Acceptance
- [x] 窗口内第 N+1 起返回 queued，事件不丢失、不落 failed。
- [x] 取消事件终态 cancelled 且带 retryable/compensation/suggested_command。
- [x] 返回体含计数与逐条 seq+原因。
- [x] 排队补派重新过准入窗口，按窗口余量逐批放行，未获准入者留 queued（不整批突发）。
- [x] ≥300 次同规模回归：取消数为 0 或全部可重试可定位（限流把突发约束在窗口内）。