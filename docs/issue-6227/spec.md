# Issue #6227 — a2a_event 派发入口同源幂等去重（Spec 对齐）

> 权威需求：Issue #6227 评论 id=207795232（Spec v2），目标分支 `weekly-mys`。
> 本文只记录本仓实现对齐的验收点，避免与 Issue 正文漂移。

## 目标
同一 a2a_event 的派发只允许一个会话进入运行态。事件派发入口（`run_a2a_dispatch`，
a2a_dispatch / events redispatch / webhook 三入口汇聚处）派发前做同源幂等校验与
原子加锁；命中「同 Issue + 同源事件已 running/completed」时拦截派发并落
`event_skipped` 原因，不产生第二个会话。

## 现状（代码事实）
- 落库侧已有 `append_guarded_a2a_event`（时间窗/活跃重复/fingerprint 台账）。
- 派发侧只有终态重放（#2508）与同根因归并（#5220）门禁，缺少对「两个已落库同源
  a2a_event」的派发前去重；跨进程时落库侧 `db_lock`（进程内 RLock）不互斥，两个
  同源事件可分别落 running 并被分别派发。

## 去重键
1. **event seq 优先**：payload 的 `source_event_seq` / `source_seq` / `ref_seq`
   （含 `*_scope`）非 0 时，以该源事件 seq 作为同源键。
2. **a2a 业务去重键兜底**：无源 seq 时使用 payload 的 `idempotency_key` /
   `dispatch_fingerprint` / `fingerprint`。
3. title/summary 仅作同源佐证写入审计 detail，不单独作为拦截条件。
4. 同源判据只取派发入口 `evt` 已携带的 payload（payload/payload_raw），
   不回读 `events` 表兜底：evt 缺同源键即 `no_key` 放行。

## 事故形态核对（seq=190363/190364）
- 上报两条事件仅同 title/summary/created_at，payload 无
  `source_seq` / `idempotency_key` / `dispatch_fingerprint`。
- 按去重键定义，该形态无同源键 → 本闸 `no_key` 放行（no-op），
  title/summary 不单独作判据（与 Spec 决策一致）；回归用例已覆盖该形态并断言
  不产生伪同源 skipped 留痕。
- 若需拦截该真实形态，须在落库侧为该类 a2a_event 补写同源键
  （`source_seq` 或业务幂等键），属落库侧改造，不在本 PR 范围。

## 原子性
- 复用 `grape_t_a2a_dispatch_fingerprint` 台账的 `UNIQUE(repo_key, fingerprint)`
  跨进程原子占位：同源键并发只有一路 `claimed`，其余 `duplicate`。
- **校验与置 running 同台账事务**：`claim_dispatch_fingerprint(..., bind_event_seq)`
  首次 INSERT 即写入真实 `event_seq` 与 `status=running`；窗口过期/失败回收的
  UPDATE 也一次性绑定新 seq，不存在 claim→bind 分两次事务的空占位窗口。
- 台账行绑定真实事件 seq；事件 failed/cancelled 时，下次 claim 回读事件真实状态
  自动回收，允许合法重试。duplicate 回执 `seq` 指向真实 holder，可追溯。
- 同一事件 seq 再次到达时台账指向自身，按 `duplicate` 拦截（同一事件只允许一个
  派发会话），不再因指向自身而放行为 `claimed`。

## 验收
- [x] 同一 a2a_event（同源键）只派发一次，重复事件被拦截。
- [x] 命中重复时写 `event_skipped(reason=duplicate_same_source)`，detail 含
      existing_seq/status/dedup_reason，可追溯。
- [x] 回归：同刻两条同源 a2a_event，只有一个进入派发，另一条被拦截且原因可查。
- [x] `force` / `reissue`（人工强制/重派）保持越过语义；现有测试全绿。
- [x] 事故形态（仅 title/summary/created_at、无同源键）复核为 no-op，回归覆盖。
- [x] `scripts/p4/scan_cross_domain_reads.py --check` 通过；基线仅同步行号漂移。

## 范围外
- 已在运行的重复会话补偿清理（历史数据修复）。
- 其它 event_type 的派发语义重构。