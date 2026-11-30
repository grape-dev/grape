# Task 清单（#4742）

- [x] T1 判据函数 `_runtime_claimable_reason_locked` / `chat_target_claimable_reason`（service.py）
  - 落点：`src/domains/runtime/engine/service.py`（闸门序列 = `engine_health_ok` → 远端 probe ∈ {ok,pending,''} → `backend_health.claim_allowed` → 凭据 active；定向 claim 的 SQL 只按 `runtime_id + status='queued'` 取任务，故本判据不判 tag/scope）
- [x] T2 `_check_stale_queued_tasks` 空绑定 chat 收敛段 + `_fail_task_chat_unclaimed`
  - 落点：同文件；覆盖 `pool_engine_ids` 为空 + `event_type='chat'` 的存量行，阈值沿用 `HEALTH_STALE_QUEUED_THRESHOLD`（不新增魔法值）
- [x] T3 `kernel/chat_queue_metrics.py` + insight registry 注册
  - 落点：`src/kernel/chat_queue_metrics.py`、`src/domains/insight/observability/__init__.py`；`/metrics` 已出现 `grape_chat_queue_unclaimed_total` 的 HELP/TYPE
  - 计数口径：`record_unclaimed_once` 按任务去重（同一任务同一 outcome 只计一次），避免逐轮扫描把 Counter 变成「扫描轮次 × 停留任务数」
- [x] T4 chat.py：`_enqueue_chat` 与 `/send/stream` 入队门禁 + `pool_engine_ids`/`pool_engine_source="auto"` 绑定
  - 落点：`src/domains/runtime/routes/chat.py`；两条路径门禁同源（`chat_target_claimable_reason`）
  - 复审补充：`_enqueue_chat` 补齐与 stream 一致的「远端离线/心跳超时 → 按 backend 名换在线引擎」兜底，消除「stream 能换引擎、send 直接报不可认领」的不对称
- [x] T5 回归测试 `tests/runtime/test_issue_4742_chat_stale_queued.py`
  - 11 个用例：判据三态、空绑定 sweep 三态、计数可区分、send 入队/拒绝（含吊销凭据）、stream 门禁
- [x] T6 门禁：pytest（新测试 + #253/#3482/#2245 回归）+ `make lint` + `check-arch.py`
  - 新测试 11 passed；回归 70 passed；`check-arch.py` PASS
  - `make lint`：本机缺 ruff（`pip install ruff` 无可用索引）→ F811 门禁无法在本地闭环，改由 CI 承担；此项在 MR 描述中已如实记录