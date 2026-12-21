# Plan: Issue #6507

## 统一语义
`runtime_session_id` 为空且 `started_at` 距 now ≥ `CLAIM_NO_SESSION_FAIL_SECONDS`（默认 90s）→ 引擎启动失败一次性收敛：任务 failed、busy_slot 归还、事件 failed + 专用 failure_info。两条回收路径共用同一阈值、文案与归因常量。

## 改动点（文件 → 位置）
1. `src/domains/runtime/agents/failure_info.py`：新增 `ENGINE_START_FAILURE_ERROR_TYPE = "EngineStartFailure"` 与失败文案构造函数（含已等待时长）。
2. `src/domains/runtime/routes/runtime.py`（`runtime_recover_orphans`）：去掉无会话分支的 `attempts>=1` 前置条件，超阈值首轮即判死；失败原因/归因按路径分别记录，无会话走 `EngineStartFailure`，封顶仍走 `AttemptsExhausted`。
3. `src/domains/runtime/engine/sweep_no_session.py`：删除 `MAX_NO_SESSION_RETRIES` 回队重试，所有候选直接 failed 终态；级联事件透传 `EngineStartFailure`。
4. `src/domains/runtime/engine/service.py`：`_cascade_event_terminal(_impl)` 增加可选 `failure_error_type`，覆盖补偿归因推导的 error_type，使 sweeper 路径与 routes 路径归因一致。
5. 测试：更新 `tests/runtime/test_3353_no_session_requeue.py` 为新语义；更新 `tests/api/test_recover_orphans_optimization.py` 中通用孤儿用例（补 `runtime_session_id` 表示会话确曾建立）并新增无会话超阈值用例；`tests/runtime/test_issue_1750_recover_orphans_active_whitelist.py` 的通用孤儿种子补会话值。

## 关键决策
- 无会话超阈值不再回队：用户反馈的 `AttemptsExhausted` 正来自无效重派；阈值内仍保留启动窗口。
- 专用 `error_type` 与 `AttemptsExhausted` 分离，区分「引擎没起来」与「重试耗尽」。
- 级联归因用可选参数透传，避免 sweeper 依赖 route 层的手工事件回写（锁序不同会死锁）。

## 测试门禁
`pytest -q tests/runtime/test_3353_no_session_requeue.py tests/runtime/test_issue_1750_recover_orphans_active_whitelist.py tests/api/test_recover_orphans_optimization.py`；`make lint`；`python3 scripts/check-arch.py`。