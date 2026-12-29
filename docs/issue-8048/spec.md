# Spec: Issue #8048 — Hermes 会话复用刷新任务级 token 环境

## Objective
修复 A2A 回边（qa → issue）新建任务在同一工位复用上一轮 Hermes 会话时，shell 环境沿用上一任务已撤销 `GRAPE_SESSION_TOKEN`，导致新任务首调 401 SNAPSHOT_EXPIRED 的问题。

## Scope

### In Scope
- `src/domains/runtime/agents/hermes_acp.py`：Hermes 隔离 gateway 的任务级环境刷新（任务 id/token 指纹变化时重建 gateway 环境，保留 state.db 会话续接）。
- `src/domains/runtime/engine/agent.py`：worker 起跑前任务 token 有效性自检与当前任务 env 重取兜底。
- 新增回归测试覆盖 session resume + 上一任务已终态/任务 env 变化场景。

### Out of Scope
- token 签发/撤销生命周期口径。
- A2A 回边派发策略与任务成败判定。
- 前端展示层。

## Acceptance Criteria
- A2A 回边且前一任务已终态（token 已撤销）时，新任务首调不再返回 401 SNAPSHOT_EXPIRED。
- 复用 Hermes 会话时 shell 内 `GRAPE_TASK_ID` / `GRAPE_SESSION_TOKEN` 为新任务值。
- worker 起跑前发现 token 失效时自动重取当前任务 env 恢复。
- 新增单测覆盖 session resume / 任务 env 变化场景，相关现有测试全绿。