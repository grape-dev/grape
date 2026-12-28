# Issue #7665 任务拆解

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| 1 | 通知入队三态出口（queued/no_target/no_user/send_failed） | `src/domains/runtime/im/notify.py` | 已完成 |
| 2 | awaiting 通知触发处接入降级分支 | `src/domains/runtime/issues_center.py` | 已完成 |
| 3 | 降级记录、指标与聚合限频 | `src/domains/insight/observability/notify_degraded.py` | 已完成 |
| 4 | outbox 终态失败/过期落降级 | `src/domains/runtime/im/outbox.py` | 已完成 |
| 5 | 无目标/发送失败/正常三态与真实落盘测试 | `tests/runtime/test_issue_7665_awaiting_notify_degraded.py` | 已完成 |

## 验收映射
- 无目标不静默 → 任务 1+2（state=no_target，reason=no_im_target）
- 发送失败可观测 → 任务 1+2+4（入队失败 + outbox 终态/过期，reason=send_failed）
- 降级事实可定位且聚合 → 任务 3（事件 payload + 指标 + 幂等窗口）
- 有目标行为不变 → 任务 1+5（queued 不落记录，原入队路径）
