# Plan: Issue #5434 — 持锁派发自死锁与清理冻结

## 根因链
```
_check_stale_queued_tasks (with db_lock)
 → _fail_task_with_reason → _sync_event_failed → update_event_complete
 → _drain_a2a_queue_after_terminal（无运行 loop → 同线程内联）
 → drain_queued_a2a → _claim_and_dispatch_queued → run_a2a_dispatch
 → asyncio.run(bus.emit(handoff)) → dispatch_node → _dispatch_emit
 → run_in_executor(_enqueue_via_pipeline) → 线程池线程取 db_lock
 → RLock 跨线程不可重入 → 持锁者在等 future、线程池在等锁 = 永久互等
```

## 关键设计决策
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 派发执行线程 | 恒线程池 / 按持锁状态 | 持锁→同线程；否则线程池 | RLock 同线程可重入，跨线程回取才是死锁根因 |
| 同步投递兜底 | 无超时 / 总超时 | `wait_for` 总超时（默认 30s，可 env 覆盖） | 防派发异常时调用线程永久挂起 |
| 超时语义 | 判死 / 回滚 queued | 回滚 queued + 退避 | 未确认派发不是确定性失败，巡检/终态 drain 会补派 |
| 持锁时 drain | 同线程内联 / 卸载后台 | 卸载独立单线程执行器 | 等调用方释放锁后再派发，派发不再压在锁内 |
| 入口持锁守卫 | 无守卫 / 检测并降级 | 检测持锁→后台线程投递 | 防御性避免在持锁线程内联 emit |
| task_messages 清理 | 加索引 / 出锁分批 / 停用 | 默认停用（env 可恢复） | 无 created_at 索引、当前可删 0 行，停用零风险；加索引留低峰单独评估 |

## 实施步骤
1. `pipeline_executor`: 新增 `_enqueue_lock_aware`，emit/serial/parallel 按持锁状态选线程。
2. `a2a_dispatch`: 新增 `A2ADispatchTimeout` 与 `_run_handoff_emit_bounded`；
   无运行 loop 且调用方持锁时卸载后台线程；超时向上抛，不回退 legacy。
3. `event_store`: 终态 drain 在调用方持锁时提交到 `a2a-drain` 单线程执行器。
4. `event_pipeline`: 新增 `_requeue_queued_event`；drain 捕获超时回滚 queued。
5. `table_maintenance` + `main.py`/`grape_server.py`: 清理默认停用开关与启动门控。
6. 测试：同线程/线程池、超时、回滚、drain 卸载、清理开关。

## 复审修复（QA 两轴审查 PR #2912）
| 问题 | 修复 |
|------|------|
| `_not_before` 退避对带 blocking_seqs 的普通排队事件不生效 | 在唯一 claim 收口 `_claim_and_dispatch_queued` 统一校验 `_not_before`，drain/reconcile/delayed 三入口全部覆盖 |
| `wait_for` 超时回滚与在途派发重复 | `_requeue_queued_event` 回滚前查 `agent_tasks(event_seq=qseq)`：已物化 = 派发已开始 → 保持 running 不 requeue |
| deferred handoff 失败留 running 空洞 | `_emit_handoff_deferred` 失败（submit/run 异常）回调 `_requeue_queued_event` 回滚 queued + 退避 |
| 验收 1/3/5 无测试 | 新增 watchdog/1s 释放、20×3 压测、drain 清零且交棒计数不降三组用例 |
| `_caller_holds_db_lock` 三副本口径分歧 / 私探 `_is_owned` | 三处统一改用 `kernel.db_registry.db_lock_held`，删除 event_store 私有锁探测 |
| 命名误导 | `_enqueue_bounded` → `_enqueue_lock_aware`；`_drain_a2a_queue_after_terminal_no_lock` → `_drain_deferred` |
| 清理开关重复门控 | 单点收敛在 `cleanup_old_task_messages`，调度入口不再重复判定/打日志 |
