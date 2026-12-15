# Plan: Issue #6447

## 现状（weekly-mys 基线）
- 执行态租约 `.grape-workspace-lease.json` + 心跳续期已存在（#5044/#6118），
  `workspace_in_flight` = 租约有效 或 DB dispatched/running。任务活跃时不会被回收。
- 缺口：自动回收路径只做「归档后删除」，没有「脏则跳过回收」的闸门。一旦活跃判定
  （租约/DB）因进程崩溃、心跳线程中断或调度状态漂移而失真，带未提交改动的执行态
  工作区仍会被整体归档删除，现场丢失。
- `patrol_workspaces` 与僵尸兜底 `guard_issue_workdir_removal` 均 archive-and-delete，
  缺少 git status 最后一道闸。

## 实现
### M1 续租（沿用）
- `repogit.begin_workspace_lease` 心跳按 `GRAPE_WORKSPACE_LEASE_HEARTBEAT_SECONDS`
  或 TTL/3 续期；回收判定读租约 `expires_at`。回归用例固化「长任务叠加续租」。

### M2 回收前 dirty 守卫（本次核心）
- 新增 `worktree_guard.workspace_reclaim_guard(path, token, now)`：
  - 无 `.git` → allow；
  - 租约有效 → skip/live_lease；
  - `_porcelain_entries_all` 不可读 → skip/scan_failed；
  - 白名单外 dirty/untracked（排除平台物化目录与可重建大目录）→ skip/dirty + 告警；
  - 干净 → allow。
- `guard_issue_workdir_removal` 增加 `skip_if_dirty` 开关：僵尸兜底两条调用传 True。
- `patrol_workspaces` 带标记目录删除前调用守卫，dirty → `kept+1`。

### M3 独立回收
- 巡检与僵尸兜底均按目录逐个判定/删除，本改动不引入批量删除；
  回归用例断言活跃/脏 issue 保留、另一干净超期 issue 独立回收。

### M4 回归
- `tests/runtime/test_issue_6447_workspace_reclaim_guard.py`：
  租约续期存活、dirty/untracked 跳过+告警、脏工作区改动保全、干净超期独立回收、
  巡检 dirty 保留 / clean 回收。

## 风险
- 脏工作区跳过回收 → 可能堆积：告警含 `workspace/reset` 人工释放路径；终态清理
  （`cleanup_issue_worktree`）不受本闸影响，任务正常结束仍会被清理。