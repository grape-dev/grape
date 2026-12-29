# Issue #8153 — 任务令牌续签校验任务终态与撤销标记（Spec）

## 目标

修复 `POST /api/tasks/{task_id}/token/renew` 未校验任务终态与令牌撤销标记的缺陷，
终态任务的旧 `tk_` 令牌（宽限期内或已过期未清理）不得再换发新令牌。

## 范围

1. `src/domains/mgmt/public/__init__.py`：`session_token_by_sha` 查询结果带出 `revoked_at`。
2. `src/kernel/auth_sdk/auth_token.py`：`inspect_session_token` 暴露 `revoked` / `revoked_at`，
   保留宽限期与过期的既有 `status` 语义。
3. `src/domains/runtime/routes/tasks.py`：`renew_task_token` 校验 `agent_tasks.status`
   属于 `TERMINAL_TASK_STATUSES`，并拒绝带 `revoked_at` 的令牌，返回 403
   `TOKEN_REVOKED_OR_TASK_FINISHED`。
4. `src/domains/runtime/engine/service.py`：`sync_task_session_token` 对终态任务返回空串，
   不轮换、不写入新 `session_api_tokens` 行。

## 非目标

- 令牌表结构与定时清理任务改造；
- 其他令牌类型（LLM broker、机器人令牌）的吊销策略；
- 通用鉴权中间件或权限模型改造。

## 验收

- `completed` / `failed` / `cancelled` 任务调用续签，无论宽限期内还是已过期，均被拒绝且不签发新令牌。
- `sync_task_session_token` 对终态任务返回空串且不写入新行。
- 运行中任务 TTL 过期后仍可续签自愈。
- `inspect_session_token` 对带 `revoked_at` 的令牌标识 `revoked=True`。
- 回归单测与现有测试通过。
