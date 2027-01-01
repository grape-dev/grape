# Issue #7826 需求文档

手工 redispatch 的选机链路与统一派发判定/认领链同尺子：不得选中 `dispatch_blocked`（含 low_score、连败、心跳/执行器不可用、并发/worker 容量、provider 容量）的 worker；选机失败或候选被屏蔽时返回明确原因与逐候选排除明细，避免反复派回同一坏 worker。

验收：
- `dispatch_blocked=true` 或健康分低于阈值的 worker 不被 redispatch 选中；
- 同一候选集下 redispatch 过滤结果与统一派发判定一致；
- 无可用候选时返回原因码、屏蔽明细与候选摘要；
- 新增回归测试覆盖上述场景。