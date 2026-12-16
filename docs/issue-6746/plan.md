# Plan — Issue #6746（M1：A + C）

## A｜客户端止血（agent.py 认领循环）
- 冲突分支先求占位者：`active_tasks` 中映射到该 sid 的 tid 集合。
- 「在跑」证据 = 该 tid 同时登记在 `active_task_objs` 与 `active_run_tokens`（认领处三项成对登记）。
- 占位者集合为空 → 幽灵槽：`active_sessions.discard(sid)` 后按正常认领路径接管（幂等）。
- 占位者非空 → 维持原退回语义（requeue），并携带 `run_token`（新任务 `started_at`）+ `session_conflict=True`。
- 与既有同 tid 代次判定（`tid in active_tasks` 且 `run_token` 变化 → purge 重启）互补：同 tid 走代次，
  异 tid 的同会话冲突走本节。

## C｜服务端兜底（routes/runtime.py + service.requeue_task）
- `RequeueBody.session_conflict` 透传到 `client.requeue(..., session_conflict=...)`。
- `_requeue_session_conflict`（service）：
  1. `session_retry_count + 1`；达 `SESSION_CONFLICT_MAX_RETRY`（3）→ `status=failed`，
     `result_text` 标注「会话槽异常」，事件同步 `failed`，释放槽位。
  2. 未达阈值 → 回 `queued`，**不写** `serial_wait_since`（年龄继续累计）；
  3. 池任务复位 `runtime_id=0` + 清空 `pool_engine_ids/uids` + `pool_engine_source=degraded`，
     让下一轮派发换引擎；定向任务不改路由，只在 `errors` 留痕。
  4. `errors` 追加 `SESSION_SLOT_CONFLICT`（含拒绝引擎 id、次数），可枚举归因。

## 测试 seam
- A：`_run_loop(_test_active/_test_active_tasks/_test_active_task_objs/_test_active_run_tokens)` 驱动真实认领循环。
- C：内存 SQLite + `service.requeue_task(session_conflict=True)` 直接驱动。

## 风险
- A 判定写宽会放真实在跑会话进来并发双跑 → 以「三项登记齐全」为在跑证据，幽灵仅在占位者集合为空时成立。
- C 让反复回炉更快落终态 → 预期收窄（无限循环 → 有终点）。