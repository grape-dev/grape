# Issue #7692 — 任务拆解

1. `VcsApiClient.list_open_issues()` 只读分页枚举。
2. `issue_backfill` 模块：批次/明细表惰性建表、枚举、跳过判定、补发复用、
   单条幂等键写回、批次锁、后台执行、统计。
3. `_issue_opened_pipeline_trigger` 增加 `backfill_batch_id`（payload 标记）。
4. `event_store.set_event_idempotency_key`（唯一索引保护）。
5. 托管完成 `_finalize_host_write` 异步入队（仅成功态）。
6. 管理端 POST/GET 路由（手动重跑 + 结果查询）。
7. 新增测试覆盖回填 / 幂等 / 跳过 / 统计。
8. 自审查 + 七项门禁电池 + 建 PR + A2A QA。