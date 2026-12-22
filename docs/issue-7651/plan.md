# Issue #7651 — 方案设计

## claim()
1. 新增 `_recover_stale_dispatched()`：锁外读取超时 dispatched 行，单条批量查询
   `task_messages` 判定活跃；查询异常 fail-closed（不回收、不杀进程、不进锁），
   记 WARNING 与 `record_rejected(0, "stale_activity_unreadable")`。
2. 未活跃任务先锁外按 runtime 批量解析 backend 并采集旧引擎 pid 快照；锁内按
   `status='dispatched'` 原子重排 + 槽位/事件终态同步；确认回收成功后再锁外只终止
   快照内的旧 pid（不按 cwd 重扫，避免误杀回收后新起的同 cwd 引擎）。
3. 新增 `_claim_runtime_candidates()`：锁外分页枚举定向任务与池任务，按活跃会话
   快照过滤；`claim()` 锁内只复核候选状态/守卫并原子 UPDATE，不再有最多 20 次重查询。

## repogit
1. `_branch_vs_baseline(..., fetch=)` 与 `_refresh_baseline_ref(..., fetch=)` 支持
   关闭内部网络刷新。
2. `ensure_issue_worktree_impl()` 在进入 `_repo_lock` 前预刷新一次 `origin/<base>`；
   锁内三处 `_branch_vs_baseline` 传 `fetch=not _base_prefetched`（预刷新失败才重试一次），
   inspector 基线刷新传 `fetch=not _base_ref_visible`（`clone --shared` 独立 refs 回退锁内 fetch）。
3. `_validate_issue_baseline()` 复用 `baseline_refreshed` 标志跳过锁内重复 fetch；
   `clone --shared` 降级建树的 refs 不被 base 预取覆盖，保留锁内 fetch 回退（棘轮登记）。
4. `align_diverged_worktree` / `_self_heal_diverged_branch` 仍保留在锁内：它们是 worktree
   原子改写而非网络 fetch，拆锁需决策/租约设计，登记为后续独立项。

## 门禁
- `scripts/check_lock_heavy_ops.py` 用 AST 扫描 `db_lock`/`_repo_lock` 块内的调用名、
  `_run_git` 字面参数；存量用 `configs/lock_heavy_ops_baseline.json` 棘轮登记。

## 风险
- 锁外枚举与锁内状态之间可能被并发改动 → 锁内复核 + 条件 UPDATE 保持原子性。
- fail-closed 时 stale 任务暂不回收 → 告警/指标可见，下一轮查询恢复后自动重试。
- `ensure_issue_worktree_impl` 无条件预刷新一次 `origin/<base>`（含全新建树/PR head
  模式），换取锁内 refs 读取零网络往返；预刷新失败仍回退锁内单次 fetch 重试，不改变正确性。
