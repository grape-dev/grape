# Issue #7103 方案设计

## 写入侧

1. `_insert_event_row` 新增可选 `skill` 参数（默认空串），INSERT 时写入 `events.skill`；
   该列已有 DDL 默认空串，既有调用方不传即保持原行为。
2. `append_event` / `append_queued_a2a_event` 新增可选 `skill` 参数并透传给 `_insert_event_row`。
3. `webhook._enqueue_a2a_queued` 透传入队前已解析的 `skill_name`；A2A 直派
   `append_event` 调用点透传同一 `skill_name`（此时 `_a2a_queue.dispatch.skill_name`
   亦为同一值，保证同源）。

## 退避重排队

`requeue_a2a_event_engine_unreachable` / `mark_a2a_queue_retry` / `mark_a2a_queue_expired`
仅更新 `status` / `payload` / `result` 等列，不触碰 `events.skill`，因此重排队天然保留。

## 读侧

`routes/events.py` detail 及 issue 事件聚合 `issues.py` 已直接读 `events.skill`，落库即生效，
无读侧改动。

## 测试

新增 `tests/runtime/test_issue_7103_event_skill_persistence.py`：锁定 queued 顶层 skill
与 dispatch 快照一致、dispatched 落库、以及三类重排队后 skill 保留。
