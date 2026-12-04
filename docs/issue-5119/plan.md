# Issue #5119 实现方案

## 1. 阶段守卫（event_store）

新增跨通道共用能力，复用现有 `event_active_guard`：

- `stage_dispatch_key(repo_key, issue_id, agent_type)`：可读的规范键
  `issue-stage:<repo>:<issue>:<agent>`，用于日志/审计（唯一约束仍由守卫表主键承担）。
- `get_event_guard_holder(...)`：读取当前守卫持有者，联表回读事件类型/状态。
- `claim_stage_guard(repo_key, issue_id, agent_type, allow_seq=0)`：
  - `INSERT OR IGNORE` 原子抢占；
  - 抢占失败 → 回读 holder；若绑定事件已终态/缺失则回收陈旧守卫并重试一次
    （覆盖直接 SQL 写终态的旁路，避免残留守卫永久阻塞）；
  - 超龄（>30min）`seq=0` 残留（已抢占但事件未回填即崩溃）同样 in-band 回收重抢；
    `purge_stale_event_guards` 的 keyset 只扫 `seq>0`，覆盖不到这一形态；
  - `allow_seq` 允许同一 seq 幂等重入（redispatch / drain 自身）。

## 2. a2a 直派（append_guarded_a2a_event）

在既有 window/active/fingerprint 复查之后、事件落库之前，原子抢占阶段守卫：

- 抢不到且 holder 非本事件 → 返回新门禁 kind `cross_channel_active` + holder；
- 落库成功 → 回填守卫 `seq`；落库失败/异常 → 释放本次抢占（seq=0）。

`issue_updated` 侧无需改动即可感知：其落库线程本就 `INSERT OR IGNORE` 该表，
a2a 持有守卫时会被判 `duplicate_active_task`。

### 2.1 `force=true` 设计豁免

`force=true` 是显式人工越权开关，语义上必须能越过阶段守卫（否则修复轮会断链）：

- 仍先尝试 `claim_stage_guard`；抢到则落库后回填 seq，后续非 force 派发可见；
- 抢不到（已有 `issue_updated`/a2a 在跑）→ 写
  `event_skipped(reason='force_stage_guard_override')` 后照常派发第二条 running
  事件。这是**有意保留的重叠**，不是缺陷：静默拒绝会破坏 force 的恢复语义，
  代价以审计行显式记录。`detect_concurrent_running_overlaps` 会在下一轮巡检把
  该重叠组写 `dispatch_overlap` 告警。
- 回归看护：`test_force_endpoint_dispatches_overlap_with_exemption_audit`（endpoint 级）。

## 3. 落库去重块（event_pipeline）

- 条件由 `event_type not in (("a2a_event",) + _COMMENT_EVENT_TYPES)`
  改为 `event_type not in _COMMENT_EVENT_TYPES`（移除 a2a 无条件豁免）。
- 保留 a2a 自身近窗去重语义：仅对非 a2a 事件执行「近 60s 同 event_type」检查，
  让 a2a 参与原子守卫但不由通用 60s 窗过度拦截（a2a 有 #1667/#4909 自有窗口）。

## 4. 排队补派（_claim_and_dispatch_queued）

queued→running 抢占同一 `db_lock` 内先 `claim_stage_guard(allow_seq=qseq)`：
- 抢不到（被其它在跑事件持有）→ 保持 queued，等待下一轮 drain/reconcile；
- 抢占成功后回填守卫 seq，派发失败时事件终态钩子按 seq 释放守卫。

## 5. 门禁响应与错误码

- `webhook._a2a_guard_skip_response` 增加 `cross_channel_active` 分支：
  留痕 `event_skipped`、结构化 `existing_seq/status/event_type`、409。
- `repo_key.A2A_GATE_ERROR_CODES` 增加 `cross_channel_active`。
- `_A2A_CONFLICT_SKIPS` / `_A2A_SKIP_REASON_CODES` 同步登记。

## 6. 并发 running 巡检（event_store + scheduler_loop）

`detect_concurrent_running_overlaps()`：
- 聚合 `events` 中同 `(repo, issue, agent)` 且 `status IN (running, dispatched)`
  的事件数 > 1 的组；
- 每组写 `event_skipped(event_type='dispatch_overlap', reason='concurrent_running_overlap')`
  + `log.warning` 告警；
- 10 分钟去重窗避免每 tick 重复刷审计。

`scheduler_loop` 每 tick 以 `asyncio.to_thread` 调用，异常不影响主调度。

## 影响面
- `src/domains/runtime/event_store.py`
- `src/domains/runtime/pipeline/event_pipeline.py`
- `src/domains/runtime/routes/webhook.py`
- `src/domains/runtime/engine/scheduler.py`
- `src/api/a2a_dispatch_guard.py`
- `src/kernel/repo_key.py`

## 测试
- 新增 `tests/runtime/test_issue_5119_cross_channel_dedup.py`：
  - 单测 `claim_stage_guard` 互斥 + 陈旧守卫回收；
  - `issue_updated` 持守卫时 `/api/a2a` 返回 `cross_channel_active` + existing_seq；
  - `a2a` 持守卫时 `issue_updated` 落库被 `duplicate_active_task` 跳过；
  - 并发多线程抢守卫只有一路成功；
  - 并发 running 巡检写入审计。
- 回归：`tests/runtime/test_event_active_guard.py`、
  `tests/runtime/test_issue_4909_dispatch_idempotency.py`、
  `tests/runtime/test_repogit.py`、`test_issue_3482_workspace_order.py`、
  `test_issue_2245_git_writable.py`。