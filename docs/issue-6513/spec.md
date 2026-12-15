# Spec: Issue #6513 — 任务派发环境变量装配（会话 token / 被审 head sha）

> Target Branch: weekly-mys | Developability: ready

## 目标

修复任务派发/执行装配的两个缺陷：

1. 任务注入的 `GRAPE_SESSION_TOKEN` 可能是刚被轮换吊销的旧值，Agent 调用 `grape`
   报 `Session token was revoked`。
2. 任务注入的 `GRAPE_REVIEW_HEAD_SHA` 可能滞后于执行时 `pulls get` 的 `head.sha`。

## 根因

- token：`claim` 先读取任务行（含 `env_extra` 快照），随后 `sync_task_session_token`
  按剩余 TTL 轮换并只回写 DB。轮换会立即作废旧 token，但 claim 响应未回填新 token，
  执行端据此注入 shell 即拿到刚吊销的旧值。
- head：`claim` 前的 `ensure_issue_worktree` 已把工作区对齐到执行时 pulls head，
  但 worker 侧 `agent.py` 只用 `setdefault` 补 `GRAPE_REVIEW_HEAD_SHA`：快照已有值时
  不覆盖，env 停在派发时刻的 sha，与工作区/实时 head 不一致。direct 路径已同步，
  worker 路径缺失。

## 验收

- claim 响应中的 `GRAPE_SESSION_TOKEN` 与 DB 中同步后的有效 token 一致；快照为空/同步失败时不抹掉既有值。
- 执行时注入的 `GRAPE_REVIEW_HEAD_SHA` 与工作区对齐的 pulls head 一致，并标注权威来源与取值时点。
- 对齐失败（未 verified）时保留旧值、不伪标为权威。

## 范围外

- token 签发/吊销生命周期策略（用户管理域）。
- 设备侧凭据注入（运行域-设备）。