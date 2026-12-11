# Plan: Issue #6472 — workspace 存活对齐与误删恢复

## 根因
- 回收判据把「活跃」限定为 `dispatched/running`：任务转成 `pending_self_report`（主控重启）
  或任务先终态而后台长门禁仍在跑时，清理路径判定无活跃任务 → 删除 worktree 与 `.git-session`。
- 租约只覆盖任务执行期（终态释放），不跟踪任务派生的后台子进程 → 终态回收无视门禁进程。
- 误删后只有删除型 `workspace/reset`，缺可重入的重建入口，只能降级 API 取件。

## 方案
### M1 回收前置终态校验
- `cleanup._query_active_issue_sessions` 活跃口径 = 「非终态」：终态集合
  `(completed,failed,cancelled,timeout_failed)` 是唯一放行条件，其余状态（含
  `pending_self_report` 与 `NULL` status 异常行）视为任务仍占用工作区。
- done-issue / 僵尸 TTL 两条回收路径据此跳过非终态任务工作区。
- 建树复用闸门 `_active_issue_sibling_tasks` 只把 `dispatched/running` 视为并发写者：
  `queued`（未落盘）/`pending_self_report`（已结束执行）由回收闸门保护工作区，但不触发
  `WORKSPACE_REUSE_BUSY`，避免仅排队/待自报的兄弟使正常复用误判。

### M2 后台子进程存活引用
- `repogit` 新增 `.grape-workspace-children.json`（issue_dir 内，git 敏感面排除），登记任务
  派生进程组 pgid。`executor._run_once_impl` 挂 `start_new_session` 的 agent 进程组后登记。
- 读取时剪掉已退出/超 TTL（`GRAPE_WORKSPACE_CHILD_TTL_SECONDS`，默认 6h）引用；
  `workspace_in_flight` 与 `cleanup_issue_worktree` 在存活引用非空时保留工作区。
- 操作者显式重置/重建以 `force=True` 越过存活引用（人工处置优先）：`POST .../workspace/reset`
  路由以 `force=True` 调用 `cleanup_issue_worktree`。

### M3 重建入口
- `repogit.rebuild_issue_workspace`：复用 `ensure_issue_worktree` 重建 worktree（含凭据
  gitdir），从最近平台快照恢复 `.skills` 等物化资产，任务在飞时重挂执行态租约。
  重建成功以目录与凭据 gitdir 均就位为准（`ok` 要求 `git_session`）。
- 新增 `POST /api/issues/{id}/workspace/rebuild`（与 reset 同源鉴权 + admin_action 审计）：
  Body 携带可选 `task_id`，非空时透传给 `rebuild_issue_workspace` 重挂租约。

## 风险
- 进程组 pgid 复用：以登记时间 TTL 兜底剪除，避免工作区被永久钉死。
- 引用泄漏：终态兜底回收仍由 TTL 强制放行。