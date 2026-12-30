# Issue #7815 需求文档

修复未领取即进入终态的任务在事件详情中 `queue_wait_seconds` 随当前时钟持续增长的问题，使终态任务等待时长稳定且不超过总耗时。

- 等待终点优先级：`task_started_at` → `completed_at - duration` 回推 → `completed_at / event_completed_at` → 仅未终态未开始取当前时刻。
- 保持 `max(created_at, serial_wait_since)` 起点、历史数据回退、非负保护与空执行时长语义，不填充 `task_started_at`。
- 事件详情顶层与嵌套 `queue_wait_seconds` 同源一致，终态两次回读不增长。
- 回归覆盖未领取失败、取消、串行等待、事件结束回退、正在排队、正常领取六类场景。
