# Spec: Issue #5434 — worker 持锁派发跨线程自死锁 + 90 天清理全表扫冻结

> 来源：Issue #5434 Spec（issue agent 发布，评级 ready）| 目标分支：weekly-mys

## Objective
- 修复 worker 进程「持锁派发 → 线程池回取同一把 db_lock → 跨线程自死锁」导致的
  进程级不可恢复故障（db_lock 永不释放、全端点 503、任务派发停摆）。
- 消除 `task_messages` 90 天清理在 db_lock 内全表扫描造成的单次 20–23s 全局冻结。

## Scope
### In
- A 档止血：`_dispatch_emit` 按持锁状态选择同线程执行；handoff 同步投递加总超时。
- B 档根治：终态 drain 在调用方持锁时卸载后台线程；派发超时回滚 queued；
  `run_a2a_dispatch` 入口持锁守卫。
- C 档清理：默认停用 `task_messages` 90 天清理（无 `created_at` 索引，当前可删 0 行）。

### Out
- bg 持锁看门狗处置策略、db_lock 作用域收敛（单独立项）。
- 灌单限流与去重（#5427）。

## Acceptance
- 持锁场景 watchdog 无 held>5s、端点 1s 内响应、锁 1s 内释放。
- `_dispatch_emit` 持锁时执行线程 tid = 调用线程；超时可回滚 queued。
- 清理默认停用（日志不再出现该任务）；需要恢复时显式开环境变量。
- a2a 交棒计数不降、drain 队列最终清零。