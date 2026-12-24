# Plan: Issue #4553

1. 终态释放：`event_store.REPLAYABLE_EVENT_STATUSES` 纳入 failed/cancelled/superseded；
   completed 默认不重派（A14 兼容，保持旧调用方幂等语义），仅 force=true 时放行；
   `a2a_dispatch_guard` 时间窗去重不再拦截 failed/cancelled/superseded；
   A2A 指纹台账 claim 使用在途状态集合（评论/同源去重保持原有集合）。
2. 显式键：a2a 入口命中 completed 事件走既有重派分支，派生新键并标记旧事件 superseded；
   `GET /api/a2a/status` 同步 replayable/replayable_by_default。
3. 回执结构：成功派发补 `dispatched=true`；跳过/幂等命中/排队/失败补 `dispatched=false`、
   `reason`、`existing_seq`、`existing_status`，并同步响应契约与 API 文档。
4. 回归：覆盖终态放行、在途拦截、显式键重派、回执字段与文档声明。