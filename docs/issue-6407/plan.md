# Plan: Issue #6407

## 落点
| 模块 | 改动 |
|---|---|
| `src/api/a2a_dispatch_rate_limit.py` | 新增：滑动窗口准入、配置、计数快照、批量汇总 |
| `src/api/a2a_dispatch.py` | 派发前准入；超限转持久 queued；listener 取消分支 |
| `src/domains/runtime/event_store.py` | `requeue_a2a_event_engine_unreachable` 增加 `queue_kind` / `defer_seconds` |
| `src/domains/runtime/pipeline/event_pipeline.py` | 排队补派重新过准入（`admit=True`），按窗口余量逐批放行，未准入者留 queued；巡检续投 `rate_limited` 行 |
| `src/domains/runtime/engine/a2a_dispatch_compensate.py` | 取消判定与 `cancelled + retryable` 收敛 |
| `src/domains/runtime/routes/webhook.py` | 响应回显 `summary/items` |
| `src/kernel/handoff_metrics.py` | 限流 / 取消指标 |

## 关键决策
- 限流维度取按单滑动窗口，避免 308 次同单突发波及其他单。
- 超限复用 #5418 持久 queued，不新建事件、不落终态失败。
- 排队 drain 重新过准入窗口，按窗口余量逐批放行；未获准入者原地回 queued，避免整批突发。
- 取消是终态 `cancelled`（非执行失败），重试标记落 payload，消除半创建任务。