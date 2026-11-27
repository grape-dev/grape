# Task 清单（#4742）

- [ ] T1 判据函数 `_runtime_claimable_reason_locked` / `chat_target_claimable_reason`（service.py）
- [ ] T2 `_check_stale_queued_tasks` 空绑定 chat 收敛段 + `_fail_task_chat_unclaimed`
- [ ] T3 `kernel/chat_queue_metrics.py` + insight registry 注册
- [ ] T4 chat.py：`_enqueue_chat` 与 `/send/stream` 入队门禁 + `pool_engine_ids`/`pool_engine_source="auto"` 绑定
- [ ] T5 回归测试 `tests/runtime/test_issue_4742_chat_stale_queued.py`
- [ ] T6 门禁：pytest（新测试 + #253/#3482/#2245 回归）+ `make lint` + `check-arch.py`
