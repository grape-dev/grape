# Task: Issue #5434

## A 档（止血）
- [x] `_dispatch_emit` 去 `run_in_executor` 硬编码：持锁同线程、未持锁线程池
- [x] serial / parallel 派发共用 `_enqueue_lock_aware`
- [x] handoff 同步投递总超时兜底（`GRAPE_A2A_DISPATCH_TIMEOUT`，默认 30s）

## B 档（根治）
- [x] 终态 drain 在调用方持锁时卸载到 `a2a-drain` 后台线程（`_drain_deferred`）
- [x] `run_a2a_dispatch` 入口持锁守卫（持锁→后台投递，返回 async）
- [x] 超时不回退 legacy，抛 `A2ADispatchTimeout`
- [x] 排队事件派发超时回滚 queued（`_requeue_queued_event`，带退避）
- [x] **复审修复**：`_not_before` 退避在唯一 claim 收口
      `_claim_and_dispatch_queued` 统一校验（含带 `blocking_seqs` 的普通排队事件）
- [x] **复审修复**：回滚前的幂等判据——该 seq 已物化 `agent_tasks` 则保持 running，
      不 requeue，避免 `wait_for` 超时后二次派发
- [x] **复审修复**：deferred handoff 投递失败回滚 queued（不再只 `log.warning` 留
      running 空洞）

## C 档（清理）
- [x] `task_messages` 90 天清理默认停用（`GRAPE_TASK_MESSAGES_CLEANUP_ENABLED`）
- [x] 清理开关单点收敛在 `cleanup_old_task_messages`，各调度入口不再重复判定/打日志

## 测试（验收覆盖）
- [x] 验收 1（持锁 watchdog 无 held>5s、1s 内释放）：
      `test_lock_aware_dispatch_releases_lock_fast_no_watchdog_hit`
- [x] 验收 2（`_dispatch_emit` 持锁同线程 tid / 超时抛错）：
      `test_enqueue_lock_aware_runs_same_thread_when_lock_held`
      / `test_run_handoff_emit_bounded_raises_on_timeout`
- [x] 验收 3（20 条 × 3 轮压测、无 db_lock acquire timeout）：
      `test_lock_aware_dispatch_stress_no_acquire_timeout`
- [x] 验收 4（清理默认停用、env 恢复）：
      `test_task_messages_cleanup_disabled_by_default` / `..._env_enables`
- [x] 验收 5（a2a 交棒计数不降、drain 队列最终清零）：
      `test_drain_clears_queue_and_keeps_handoff_count`
- [x] 复审新增：`_not_before` 退避 / 幂等不 requeue / deferred 失败回滚三用例
- [x] 回归：`tests/runtime/test_repogit.py` / `test_issue_3482_workspace_order.py`
      / `test_issue_2245_git_writable.py`
- [x] `make lint` / `python3 scripts/check-arch.py`