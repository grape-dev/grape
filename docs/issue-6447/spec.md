# Spec: Issue #6447 — coding 长任务工作区被提前回收导致未提交改动丢失

> Target Branch: weekly-mys | 2026-12-09 | M1–M4

## Objective
长任务（>1h）在会话活跃、尚未收尾期间，工作区不被自动回收；已写入的未提交/未跟踪
改动不丢失。

## Scope
### In Scope
- 任务活跃（租约心跳 / DB running）期间自动续租工作区 lease，回收判定以租约为准，
  不再因固定 TTL 到期即回收。
- 自动回收入口（巡检 `patrol_workspaces`、僵尸兜底 `_zombie_issue_dirs` 消费方）
  删除前执行 `git status`：白名单外 dirty/untracked → 跳过回收并落告警，改由任务
  正常收尾或人工显式释放（`POST /api/issues/{issue_id}/workspace/reset`）。
- 同批多 issue 工作区按 issue 维度独立判定，禁止合并式回收。

### Out of Scope
- 任务正常终态后的回收/清理（`cleanup_issue_worktree` / done-issue 清扫）保持现状。
- 会话/凭据管理。

## Technical Approach
- `worktree_guard.workspace_reclaim_guard`：回收前统一判定，返回
  `allow/reason/dirty/untracked/alert`。
  - 无 `.git` → allow（无版本库内容可丢）。
  - 租约有效 → skip（执行态）。
  - `git status` 不可读 → skip（无法证明可安全删除）。
  - 白名单外 dirty/untracked → skip + `log.warning`（告警含人工释放路径）。
  - 仅平台物化目录（`.skills/.project-info/.knowledge/.org-context`、可重建产物）→ allow。
- `guard_issue_workdir_removal(skip_if_dirty=True)`：僵尸兜底删除前接入守卫。
- `patrol_workspaces`：带归属标记的超期目录删除前接入守卫，dirty 保留。
- 独立回收：巡检/僵尸遍历本身按 `issues/<n>/<agent>` 目录逐个判定，不批量删除。

## Acceptance Criteria
- [ ] 长任务活跃期间 lease 随心跳续期，工作区不被回收。
- [ ] 回收前 dirty/untracked → 跳过并留告警（日志含 reset 释放路径）。
- [ ] 同批多个 issue 工作区独立回收：活跃/脏的保留，其余干净超期目录照常回收。
- [ ] 回归：模拟长任务叠加未提交改动，工作区与改动均不丢失。
- [ ] 既有测试全通过。