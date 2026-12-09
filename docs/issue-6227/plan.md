# Issue #6227 — 方案设计

## 落点
- `src/api/a2a_dispatch_idempotency.py`：新增同源派发键计算、台账原子 claim、
  skip 留痕三个能力（与既有 fingerprint 台账共用，不新建表）。
- `src/api/a2a_dispatch.py::run_a2a_dispatch`：在终态重放门禁之后、根因归并之前
  增加同源幂等闸；命中即把当前事件置 `skipped`、写 `event_skipped` 并返回
  `status=skipped / skipped=duplicate_same_source`。

## 关键实现
1. `compute_source_dispatch_key(repository, issue_number, agent, payload)`：
   - 有 `source_event_seq` / `source_seq` / `ref_seq` → `seq:<scope>:<seq>`；
   - 否则用 `idempotency_key` / `dispatch_fingerprint` / `fingerprint` → `biz:<key>`；
   - 都没有 → 返回空串（不拦截，title/summary 不单独作判据）。
   - 摘要 = `a2asrc:<sha256(repo|issue|agent|basis)[:32]>`，与 `a2afp:` 命名空间隔离。
2. `claim_source_dispatch(...)`：调用既有 `claim_dispatch_fingerprint` 做
   `UNIQUE(repo_key, fingerprint)` 原子占位，并传 `bind_event_seq=seq` 把
   「校验 + 置 running」合并进同一台账事务（不再分两次 claim/bind）；
   duplicate（含指向自身 seq）一律拦截，仅 `claimed` 放行。
   同源判据只取入口 payload，不回读 `events`。
3. `record_same_source_skip(...)`：写 `event_skipped`，reason=`duplicate_same_source`，
   detail 固定 `target/existing_seq/status/dedup_reason/title/summary`。
4. 派发入口：`if seq>0 and not _manual_replay and not force` 才执行；命中则
   `update_event_status(seq, "skipped", result=...)` 并返回可读 skipped 回执
   （`dup_of` / `handoff_seq` / `dedup_reason=same_source`）。

## 原子性与竞态
- 台账唯一键跨进程互斥；两个同源事件即使同时到达，只有一路 claim 成功。
- claim 与绑定在同一台账实现内完成；`status=running` 即派发权落定。
- 事件失败/取消后，台账回读事件真实状态并回收占位，允许合法重试。
- `force` / `reissue` 显式越过（人工恢复能力不退化）。

## 回归
- 新增 `tests/runtime/test_issue_6227_same_source_dispatch.py`：
  - 两条同 Issue/同 agent/同 `source_seq` 的 running a2a_event，依次派发，
    断言仅一条进入派发，另一条 `skipped=duplicate_same_source` 且 event_skipped 可查；
  - 无同源键不拦截（title/summary 不单独作判据）；
  - `force/reissue` 放行。

## 兼容性
- 不改事件落库语义、不改 return status 取值集合；新增 skipped 原因码与 detail。
- 台账沿用 `grape_t_a2a_dispatch_fingerprint`，无新迁移。