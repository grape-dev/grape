# Issue #7651 — 锁内重活系统性收敛（claim / 仓库工作区锁）与回归门禁

## 目标
- 收敛 `claim()` 的 `db_lock` 临界区与 `ensure_issue_worktree()` 的 `_repo_lock` 临界区，
  避免锁内批量子进程/网络 fetch/逐任务 N+1 拉长持锁时间、阻塞心跳与上报。
- 用 CI 可执行的静态门禁与回归测试固定收敛结果，防止锁内重活回流。

## 范围
### In Scope
- `src/domains/runtime/engine/service.py`：stale 回收与候选枚举移出 `db_lock`；
  活跃度查询由逐任务 N+1 改一次批量 SQL；查询失败 fail-closed；锁内只做复核 + 原子 UPDATE。
- `src/domains/runtime/engine/repogit.py`：基线 ref 的网络 fetch 在 `_repo_lock` 外预刷新，
  锁内 `_branch_vs_baseline` / `_refresh_baseline_ref` 改为只读已刷新 refs；
  `_validate_issue_baseline` 不再在锁内重复 fetch。
- `scripts/check_lock_heavy_ops.py` + baseline：锁内重活静态棘轮，纳入 `make lint`。
- `tests/runtime/test_issue_7651_lock_heavy_ops.py`：锁块静态断言、fail-closed、批量查询、
  锁外 kill 的行为回归。

### Out of Scope
- `event_pipeline` 状态袋、`a2a_endpoint` 依赖注入、全局 `db_lock` 读路径迁移。
- `align_diverged_worktree` / `_self_heal_diverged_branch` 的 rebase 拆锁：两者会改写
  worktree 与分支 ref，需先有「决定/租约」设计才能安全越过 `_repo_lock`；本轮以
  棘轮基线登记，后续独立 issue 处置。对齐前已不再发生网络 fetch（origin ref 锁外刷新）。

## 验收标准
- [x] `claim()` 的 `db_lock` 临界区不含 `_kill_stale_engine`、子进程、fetch/rebase。
- [x] stale 活跃度查询为单条批量 SQL；查询失败不回收且记告警/指标 `stale_activity_unreadable`。cwd、backend、进程探测任一无法确认时本轮不回收，分别记 `stale_cwd_unreadable` / `stale_backend_unresolved` / `stale_probe_unreadable`。
- [x] `claim()` 候选在 `db_lock` 外枚举，锁内只复核候选 + 原子 UPDATE。
- [x] `_repo_lock` 内不再做常规网络 fetch（共用 refs 的 linked worktree：基线锁外预取，锁内只读/只写本地 ref）。例外为：`clone --shared` 降级建树持有独立 `origin/*` refs，只能回退锁内 fetch（`fetch=not _base_ref_visible`，静态门禁以 `base_ref_visible_fetch` 标签登记进 baseline）；锁外预刷新失败时每处 `_branch_vs_baseline` 调用至多一次锁内 fetch 重试（`fetch=not _base_prefetched`，`prefetch_retry` 标签）；`_validate_issue_baseline` 仅在基线未预刷新（`baseline_refreshed=False`）时做一次锁内 fetch，预刷新/ref 可见时复用已刷新 refs（既有棘轮登记）。
- [x] 对外 API、状态字段、幂等/租约/重派语义不变。
- [x] 新增静态门禁通过并纳入 `make lint`；回归用例通过。
