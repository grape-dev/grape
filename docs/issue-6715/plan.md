# Plan: Issue #6715

## 根因
`trigger_pipeline=false` 只在建单请求的同步分支里跳过 `run_pipeline`，没有把「不派发」
意图写进任何派发方可读的记录。平台在 VCS 侧建出 Issue 后，GitCode 回投的 `issue_opened`
回声（以及任何重放/绕过去重台账的路径）仍按仓库默认场景派发首个节点。外部建单超时降级
路径同样丢失意图：补挂行不携带 `trigger_pipeline`，后台 finalize 无条件 `set_issue_stage('vod')`
并 `run_pipeline`，即使建单意图是「不派发」也会被拉起。

## 方案
1. `issue` 表新增 `no_dispatch INTEGER NOT NULL DEFAULT 0`（新装 DDL + 注册式迁移
   `202612130002` 补列）。
2. `ensure_issue_task` 增加 `no_dispatch` 入参：建档 INSERT / 复用 UPDATE 都写入，
   `create_task_via_issue` 以 `trigger_pipeline` 取反传入。
3. `persist_issue_no_dispatch` 在建单号落地时先写标记（缩小回声抢先窗口）；
   `is_issue_dispatch_suppressed(repo_key, issue_id)` 作为标记唯一读口。
4. `event_pipeline.run_pipeline` 在 `issue_opened` 的 `_pre_issue_id` 解析之后、路由/落 events
   之前判定标记；命中写 `event_skipped(trigger_pipeline_false)` 并返回（不产生 events 行）。
5. webhook 接入（`routes/webhook.py` 三个入口）用同一标记与 `normalize_event` 判定，
   命中则不进入队列并写审计，保证回声在接入侧即被丢弃。
6. `trigger_pending_issue_pipeline` 的 CAS `created→vod` 同时置 `no_dispatch=0`；失败回滚
   `vod→created` 时恢复 `no_dispatch=1`，避免回滚窗口内回声再派发。
7. `grape_t_issue_external_sync` 表新增 `trigger_pipeline INTEGER NOT NULL DEFAULT 1`
   （新装 DDL + 注册式迁移 `202612130003` 补列）：请求周期降级落 pending 行时持久化建单意图；
   `_finish_external_sync_row` 读回该意图，false 时 `ensure_issue_task(no_dispatch=True)`、
   保持 `stage=created`、跳过 `run_pipeline`（旧行缺列按派发处理，保持既有行为）。

## 风险与回退
- 标记读失败按「未抑制」放行，不阻断正常派发（与既有守卫 fail-open 一致）。
- 旧库缺列由注册式迁移补齐；补齐前读侧捕获异常返回 False。
- 回退：移除派发入口判定即恢复旧行为，标记列可保留。