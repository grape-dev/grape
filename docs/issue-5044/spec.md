# Spec: Issue #5044 — coding worktree 执行期存活与回收闸门 / 快照恢复

> Target Branch: weekly-mys | 2026-11-29 | M1–M4

## Objective
coding 任务执行期的预置 worktree（含物化 `.skills`）在任务生命周期内保持可用，未提交
改动不因目录被清理而丢失。

## Scope
### In Scope
- 回收时机与任务生命周期对齐：仅终态回收，执行态拒绝删除。
- 执行态租约（TTL/owner/心跳）使并发清理、重跑、超时、巡检回收均跳过。
- 中途回收前保留未提交改动（已跟踪/未跟踪）与 `.skills` 快照，并可恢复。
- 僵尸兜底 TTL 路径接入活跃会话 / 租约判定。

### Out of Scope
- 已 commit 内容找回（保留在 codebase 仓库）。
- 用户仓库侧改造。

## Acceptance Criteria
- [x] 任务执行期间 worktree 目录不再消失。
- [x] 回收只在任务终态发生；执行态下巡检 / 僵尸 TTL 均删不掉。
- [x] 中途回收可从快照恢复（含 `.skills` 与未跟踪文件）。
- [x] 回归测试覆盖（执行期存活 + 并发清理/重跑）。
- [x] 既有测试通过（新增 14 用例全绿；基线已存在的环境性失败见 PR 说明）。