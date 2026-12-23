# Issue #7103 任务拆解

- [x] `event_store._insert_event_row` 增 `skill` 参数并写 `events.skill`
- [x] `append_event` 增可选 `skill` 参数并透传
- [x] `append_queued_a2a_event` 增可选 `skill` 参数并透传
- [x] `webhook._enqueue_a2a_queued` 透传 `skill_name`
- [x] A2A 直派 `append_event` 调用点透传 `skill_name`
- [x] 核对三类重排队不清空 skill
- [x] 补 queued/dispatched 两阶段一致性回归测试
- [x] 更新 #1497 测试仅内存 schema 补齐 `skill` 列
