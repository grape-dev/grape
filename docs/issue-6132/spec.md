# Spec: Issue #6132 — ENOSPC/EDQUOT/EIO 在建树/基线阶段被误归为网络类

Issue：`[P2][缺陷] 磁盘写满（ENOSPC）在建树基线 fetch 阶段被归为 GIT_FETCH_NETWORK（网络类）并外层记为 ProcessKilled`

开发基线：`weekly-mys`。

## 目标

让本机文件系统故障（ENOSPC / EDQUOT / EIO）在 `repo_base` 取基线、`worktree_add`
建树阶段被识别为**独立的磁盘/容量错误码**，并在失败归因、主机派发、可观测三处
同源暴露磁盘语义，避免引导排障到网络/引擎进程方向。

## 范围

### In Scope
1. 新增磁盘/容量错误码单一来源：`GIT_DISK_FULL`（取基线）、`WORKSPACE_NO_SPACE`（建树）；
2. `repogit.classify_repo_base_error` 在超时之后、凭据之前增加磁盘判据；
3. `repogit.readonly_errno_reason` 保持「ENOSPC/EIO 不算只读」，另建
   `capacity_errno_reason` 仅用于归因/标记，禁止走只读降级；
4. `failure_info` 工作区错误码集合纳入两码 + 磁盘文本判据 → `WorkspaceSetupError`
   + `phase=workspace`，保留 `upstream_error_type`；
5. 复用 `backend_health.note_backend_failure` 实现失败主机熔断/认领排除；
6. `/api/obs/events` 的 `task_failed.detail` 前缀携带 `error_code` / `error_type`。

### Out of Scope
- 磁盘为何写满（#5263 / #5162）、脏树残留（#6118）、节点水位告警（#4374）；
- 自动清盘/回收动作（只做标记与避让）。

## 验收标准

- [x] `classify_repo_base_error` 对 `No space left on device` / `Disk quota exceeded` /
  I/O error 返回 `GIT_DISK_FULL`；
- [x] 纯网络错误仍返回 `GIT_FETCH_NETWORK`（既有用例不回归）；
- [x] 磁盘类失败 `failure_info` 为 `error_type=WorkspaceSetupError`、`phase=workspace`，
  且保留 `upstream_error_type`（如 `ProcessKilled`）；
- [x] ENOSPC 不触发只读降级（`readonly_errno_reason` 行为不变）；
- [x] 一次磁盘类失败后该 runtime 在冷却期内 `claim_allowed=False`；
- [x] `task_failed.detail` 前 200 字含错误码与 errno 原文；
- [x] 现有测试全绿并新增用例覆盖上述分支。

## 关键设计决策

| 决策 | 选择 | 理由 |
|------|------|------|
| 错误码粒度 | `GIT_DISK_FULL` + `WORKSPACE_NO_SPACE` 双码 | 与 repo_base / worktree 分层一致，便于按阶段聚合 |
| 判据优先级 | 超时 > 磁盘 > 凭据 > 网络 | 磁盘 stderr 无 401/403 语义，且必须早于网络兜底 |
| 归因口径 | `WorkspaceSetupError` + `phase=workspace` | 兼容既有巡检按工作区阶段分流 |
| 主机处置 | 复用 `backend_health` 熔断 + 认领排除 | 零新增派发链路，行为已验证 |