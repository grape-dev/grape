# Issue #7815 方案设计

1. `src/domains/runtime/engine/queue_timeline.py`：在 `build_timeline` 中先解析 `completed_at` 并回退 `event_completed_at`，按 `task_started_at` → `completed_at - duration` 回推 → `completed_epoch` → `_now` 确定等待终点，复用同一 `completed_epoch` 计算总耗时与执行时长。
2. 保持现有历史回退、估算标记、来源标注与 `_seconds` 非负保护不变。
3. `src/domains/runtime/routes/events.py`：确认任务创建、串行等待、开始/完成与事件回退参数传入，`queue_wait_seconds` 顶层值继续直接取自嵌套 `queue_timeline`。
4. `tests/runtime/test_issue_4471_queue_timeline.py`：补齐六类场景双固定时钟断言，并校验事件详情顶层与嵌套字段一致、终态两次回读稳定。
