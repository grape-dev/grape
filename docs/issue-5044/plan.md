# Plan: Issue #5044

## 触发点（weekly-mys 基线）
1. `repogit.patrol_workspaces`：`mtime > GRAPE_WORKSPACE_TTL_HOURS` 且不在 `active_dirs`
   即 `worktree remove --force` + `rmtree`，不看任务状态 / 租约。
2. `cleanup._zombie_issue_dirs`：`mtime > SWEEPER_ZOMBIE_TTL_DAYS` 即进入待删清单，未查
   `_active_issue_sessions()` 与租约。
3. 快照缺口：`_archive_workspace_patch` 的未跟踪清单按脏检测白名单过滤，`.skills/`
   被 `.gitignore` 忽略 → git 证据链看不到，删即丢。

## 实现
### M1 回收闸门
- `repogit.patrol_workspaces` 删除前调用 `_workspace_in_flight`：
  租约有效 → 跳过；DB `dispatched/running` 任务 → 跳过。活跃集合每轮仅探测一次。
- `cleanup._zombie_issue_dirs` 的 `_check` 前置 `_in_flight`：租约有效 / 活跃会话 /
  解析异常 → 均保守保留。

### M2 执行态租约
- 新增 `.grape-workspace-lease.json`（`WORKSPACE_LEASE`）：`task_id` / `owner` /
  `heartbeat_at` / `expires_at` / `ttl_hours`，TTL 默认 24h（`GRAPE_WORKSPACE_LEASE_HOURS`）。
- 执行链：direct（`direct_executor._execute_agent_inner`）与 worker
  （`agent._execute_task_impl`）在建树成功、物化前调用 `begin_workspace_lease`。
- 终态：`cleanup_issue_worktree` / `remove_issue_worktree_if_pushed` 删除前释放。
- 租约文件加入脏检测白名单与 per-worktree `info/exclude`。

### M3 快照与恢复
- `repogit.archive_workspace_platform_assets`：删除前将 `.skills/.project-info/
  .knowledge/.org-context` 复制到 `artifacts/workspace-<label><suffix>.snapshot/` + manifest；
  失败返回 None → 调用方拒绝删除。
- `repogit.restore_workspace_platform_assets`：从 manifest 恢复物化目录。
- `worktree_guard._snapshot_platform_assets`：reset 归档 `archive_dir/platform/`，
  纳入 manifest 记录 `platform_assets/platform_snapshot`；失败即 `ok=False`。
- `worktree_guard.restore_platform_assets`：恢复入口。

### M4 回归测试
`tests/runtime/test_issue_5044_workspace_lifecycle.py`：租约原语、巡检/僵尸闸门、
快照完整性拒删、快照恢复、终态释放。

## 风险
- 租约残留阻塞回收 → TTL + 终态强制释放。
- 平台目录快照占盘 → 仅在删除路径触发；可重建大目录（venv/node_modules）不入 reset 快照。