# 锁内重活 baseline 豁免台账

`configs/lock_heavy_ops_baseline.json` 的每一条存量都必须在本文登记豁免依据：触发频率、
失败时的行为、为何本轮不能移出锁、用哪个可观测指标判断是否恶化。无登记的 baseline 项
视为待清理，不得通过 `--update-baseline` 静默保留（见 `scripts/check_lock_heavy_ops.py`）。

本轮（Issue #7677）新增门禁规则：`_run_git` 的 `reset/checkout/am/format-patch/
cherry-pick/clean` 纳入重活动词，锁内 `for` 循环体里的逐候选 `SELECT ... WHERE id=?`
记为 `per_candidate_sql`。

## repogit `_ensure_issue_worktree_impl`（归属 #7653 / PR #4366）

以下条目位于同一条 `_repo_lock` 临界区，由 #7653 负责把慢 git / 锁内 fetch 外移。
#7653 合入 dev 后应逐条消失；本单不重复实现，只保留棘轮防止回流。

| baseline 键 | 触发频率 | 失败行为 | 不能本轮移出锁的原因 | 可观测指标 |
|---|---|---|---|---|
| `_branch_vs_baseline:prefetch_retry` | 锁外基线预刷新失败时每次 ensure 一次（正常路径 0 次） | 锁内重试 fetch，失败后按既有分支对齐/自愈路径继续 | 预刷新结果在锁外无法原子传递给锁内分支，需 #7653 重排 `_ensure_issue_worktree_impl` 的控制流 | `lock_owner("repo")` 持锁时长 + `claim: prefetch` 失败日志 |
| `_refresh_baseline_ref:base_ref_visible_fetch` | `clone --shared` 独立 origin refs 或预取失败时每次 ensure 一次 | 锁内 fetch 失败按基线不可见处理并走自愈 | 同上：refs 可见性判定与 fetch 在 #7653 的锁外对齐方案中一起迁移 | 同 `lock_owner("repo")` 持锁时长 |
| `_self_heal_diverged_branch` | 仅分支 diverged 时一次 | 自愈失败保持原分支并返回失败原因 | 自愈需要与 ensure/cleanup 互斥，迁移由 #7653 设计 lease/decision | `_repo_lock` 持锁时长、自愈日志条数 |
| `_validate_issue_baseline` | 每次 ensure 一次 | 基线不可见 → 走对齐分支 | 同 #7653 的锁外对齐/自愈迁移 | 同 `lock_owner("repo")` 持锁时长 |
| `align_diverged_worktree` | 仅 worktree diverged 时一次 | 对齐失败保持工作区并返回失败原因 | 本地 rebase/format-patch/am 的锁外版本由 #7653 提供 | 对齐日志条数、持锁时长 |
| `_run_git:reset` | 仅 diverged 对齐时一次（`reset --hard`） | 失败保持原 HEAD 并返回失败原因 | 与 `align_diverged_worktree` 同一临界区，#7653 迁移时一并外移 | 对齐日志条数、持锁时长 |

## 逐候选 SQL（`per_candidate_sql`）

`claim()` 的候选复核已按 Issue #7677 批量化，本单不保留该键。以下条目位于其它链路，
本轮只纳入棘轮，新增即失败。

| baseline 键 | 触发频率 | 失败行为 | 不能本轮移出锁的原因 | 可观测指标 |
|---|---|---|---|---|
| `_recover_stale_dispatched::per_candidate_sql` | 每轮 stale 回收，按 stale dispatched 行数一次 | 单行 detail 读取失败 → 跳过该任务（不回收、不杀进程） | 属于 #7651 已独立的 stale 回收链路，改造需重排回收控制流，超出本单 claim 批量化范围 | stale 回收持锁时长、回收条数 |
| `claim_by_tag::per_candidate_sql` (3) | `claim_by_tag` 每次 FIFO 认领，按候选数放大 | 各守卫失败 → 跳过该候选；bound 分支 fail-closed | 标签认领链路还叠加 role/placeholder/priority 守卫，批量化需整体重排，属独立后续单 | `lock_owner("claim_by_tag")` 持锁时长 |
| `runtime_recover_orphans::per_candidate_sql` | 路由层孤儿回收每次，按孤儿行数一次 | 读失败 → 跳过该孤儿 | 路由层回收链路，与 claim 侧批量化无共用控制流 | 回收接口耗时 |