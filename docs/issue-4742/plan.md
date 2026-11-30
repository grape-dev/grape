# Plan / Task（#4742）

## 切片拆解（TDD 红→绿）

1. **test**：`tests/runtime/test_issue_4742_chat_stale_queued.py` — 判据函数 + 空绑定 sweep 收敛 + 指标 + send/send/stream 入队门禁与 pool 绑定（行为级，TestClient 复用 2546 模式）。
2. **feat(service)**：
   - `_runtime_claimable_reason_locked(c, runtime_id)`（claim 尺子同序列，reason 词表同 `_claim_reject_reason`）
   - 公开 `chat_target_claimable_reason(runtime_id)`
   - `_check_stale_queued_tasks` 新增空绑定 chat 收敛段（stale_wait / stale_failed 两出口）
   - `_fail_task_chat_unclaimed`（errors 前缀 `[chat_unclaimed]`，事件终态同步）
3. **feat(metrics)**：`src/kernel/chat_queue_metrics.py`（Counter `grape_chat_queue_unclaimed_total{outcome}`，install 前 no-op）+ insight registry 注册。
4. **feat(chat)**：`_enqueue_chat` / `/send/stream` 队列分支：入队前 `chat_target_claimable_reason` 门禁（不可认领→可读错误，不入队）；`enqueue_task` 补 `pool_engine_ids=json.dumps([rid])`、`pool_engine_source="auto"`（入队即纳入 #253 收敛）。
5. 门禁：pytest 新测试 + AGENTS.md 指定回归（test_repogit / 3482 / 2245 / 253）+ `make lint` + `check-arch.py`。

## 测试 seam

- 服务级：`_check_stale_queued_tasks` / `chat_target_claimable_reason`（in-memory db，沿用 test_issue_253 fixture）。
- 行为级：`POST /api/chat/send`（queue_remote 模式）与 `/api/chat/send/stream`，mock `enqueue_task` 断言 pool 绑定 kwargs；probe failed 引擎 → `ENGINE_UNCLAIMABLE` 且不入队。
