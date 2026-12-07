# Plan: Issue #5935 — 判死归因与候选探测纳入引擎广播开关

## 1. 判定真源收敛

`_engine_facts` 继续做单一真源：

- SELECT 增列 `broadcast_enabled`；缺列（`OperationalError`）回退到旧列集并把
  `broadcast_ok` 置 `True`（fail-open）；
- 输出 `broadcast_ok` / `require_broadcast`；`usable = physical ∧ backend_ok ∧ tag_ok ∧
  scope_ok ∧ (broadcast_ok if require_broadcast else True)`；
- `_check_pool_engines_reachable` 透传 `require_broadcast`（默认 `True`）。

## 2. 归因桶

`_classify_unclaimed_reason` 在 tag/scope/backend 通过后收集 `_broadcast_off`：

- 有广播开启且可用引擎 → 走原 `all_busy` / `unclaimed`；
- 无可用引擎但 `_broadcast_off` 非空 → `broadcast_disabled`（优先于 backend/capability）；
- `require_broadcast=False` 时不产生该桶（定向语境）。

`_UNCLAIMED_REASON_TEXT` 增 `broadcast_disabled` 人话文案；`_fail_task_pool_unclaimed`
透传 `require_broadcast`。

## 3. 候选探测

`queue_starve.probe_claim_candidates`：

- 候选 SQL 补 `COALESCE(ar.broadcast_enabled, 1) = 1`，另一条 SQL 取广播关闭集；
- `tag_engines` = 两条并集；`scope_engines` 只数广播开启；`broadcast_off_engines` 数广播关闭；
- 候选全为广播关闭 → `no_broadcast_candidate`，**不进** `_STRUCTURAL_REASONS`；
- 缺列时回退到不含广播维度的 SQL（fail-open，不清空候选）。

## 4. 宽限到期收敛

`_check_stale_queued_tasks`：

- stale 查询补取 `runtime_id` / `pool_engine_source`，据此判定定向语境；
- `_has_healthy ∧ ¬_reachable` 分支先归因：`broadcast_disabled` 且 `source=auto` →
  复用 #5512 降级（清空 `pool_engine_ids`、置 `degraded`，只降一次）；
  `scene`/显式绑定 → `_fail_task_pool_unclaimed` 快速失败；
- 其他桶维持原 `_fail_task_pool_unreachable` 语义。

## 5. 测试

新增 `tests/runtime/test_issue_5935_broadcast_judgement.py`，覆盖归因桶、候选计数、
结构性标记、定向不误判、auto/scene 分流与旧 schema fail-open。