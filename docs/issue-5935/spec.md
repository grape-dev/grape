# Spec: Issue #5935 — 判死归因与候选探测纳入引擎广播开关

> 目标分支：`weekly-mys` | 关联：#5326（开关本身）、#5512（降级通道）、#5360（宽限）

## 1. 目标

把 `agent_runtimes.broadcast_enabled` 纳入**判死归因**与**候选探测**，与认领侧
`_runtime_broadcast_enabled`（`service.py`）收敛为同一把尺子：

- `broadcast_enabled=0` 引擎绑定的任务，判死文案命中 `broadcast_disabled`，不再出现 `unclaimed`；
- `candidate_count`（`CandidateProbe.scope_engines`）只统计「广播开启 ∧ scope 覆盖」的引擎；
- 绑定集合内可 claim 引擎为空、但存在广播关闭引擎时，宽限期内按 #5512 通道降级改派或快速失败。

## 2. 范围

### In

1. `service._engine_facts` 增 `broadcast_ok` 与 `require_broadcast` 入参（缺列 OperationalError 回退 fail-open）；
2. `service._classify_unclaimed_reason` 增互斥桶 `broadcast_disabled` + `_UNCLAIMED_REASON_TEXT` 文案；
3. `queue_starve.CandidateProbe` 增 `broadcast_off_engines`，候选 SQL 补
   `COALESCE(ar.broadcast_enabled, 1) = 1`（缺列回退），`_detail_kv` / `reason_text` 输出；
4. `service._check_stale_queued_tasks` 的「健康分达标 ∧ ¬可达」分支按 `broadcast_disabled`
   走 #5512 降级（auto）/ 快速失败（scene/显式绑定）；
5. 单测覆盖：归因桶、候选计数、缺列回退、定向不误判、auto/scene 分流。

### Out

- 开关本身、前端排障视图、任何 DDL / 数据迁移、#5065/#4585 既有口径改造。

## 3. 关键护栏

- `require_broadcast=True` 仅用于池/非定向语境；定向任务（`runtime_id>0` /
  `pool_engine_source=directed`）必须传 `False`，避免反向假信号；
- `no_broadcast_candidate` **不得**加入 `_STRUCTURAL_REASONS`（`structural=False`），
  避免「刚关开关等运维打开」的任务入队即判死。

## 4. 验收

- [ ] 广播关闭绑定任务：失败文案命中 `broadcast_disabled`，不含 `unclaimed`；
- [ ] 广播开启：仍落 `unclaimed`（无回归）；
- [ ] `candidate_count` 不含广播关闭引擎，`broadcast_off_engines` 准确；
- [ ] 候选全为广播关闭 → `reason_code=no_broadcast_candidate` 且 `structural=False`；
- [ ] 定向任务不误判 `broadcast_disabled`；
- [ ] 旧 schema 缺列：`_engine_facts` 与 `probe_claim_candidates` 均 fail-open；
- [ ] `source=auto` 降级一次；`source=scene` 快速失败且文案指向开关。