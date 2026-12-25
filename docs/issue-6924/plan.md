# Issue #6924 实现方案

## 关键改动
| 模块 | 改动 |
|------|------|
| `engine/sandbox_setup_retry.py` | `capacity_wait_reason()` 判定任务是否等容量；退避回队事件结果补 `[queue_reason=<reason>]`；`note_capacity_inconsistency()` 记录声明容量 > 真实池容量 |
| `engine/sandbox_resource.py` | 运行期资源不足回队事件结果同样补 `[queue_reason=<reason>]` |
| `engine/service.py` | 容量预检排队回池（`queue_wait`）时事件结果写 `[queue_reason=<queue_wait>]` |
| `engine/stall_observe.py` | 认领扫描读取 `errors`；等容量（退避占位有效）任务跳过 STALL 判定 |
| `runtime/public` + `insight/observability/alerts.py` | 新增 `SANDBOX_CAPACITY_INCONSISTENT` 聚合与 `sandbox_capacity_inconsistent` 告警规则 |
| `kernel/sandbox_status_metrics.py` | `grape_sandbox_capacity_inconsistent_total` 计数器 |

## 判定口径
- 等容量豁免只认**显式**容量排队标记：`SANDBOX_SETUP_STATS`（`retry_pending` 且占位未过期）
  或 `SANDBOX_QUEUE_STATE`（`throttle_streak>0`）。占位过期不豁免，避免 Timer 未兑现时掩盖停摆。
- 容量一致性只在 `active < max_sandboxes` 且 reason=`no_more_resource` 时命中：声明有余量
  却被池拒绝，即声明值超过真实容量。

## 兼容/降级
- 新增 errors 条目与指标均为 best-effort，失败只记日志、不阻断重试/回队主路径。
- 告警聚合查询失败只丢本项指标，不连带其它告警指标。