# Issue #8153 — 实现方案（Plan）

## 现状

`session_token_by_sha` 只取 `id, session_key, repo_key, agent_type, user_id, expires_at`，
`revoked_at` 不可见；`renew_task_token` 只读 `repo_key, agent_type`，放行 `expired` 令牌；
`sync_task_session_token` 不读任务 `status`。

## 改动

1. 查询层带出 `revoked_at`（第 7 列），既有调用方按索引 0-5 取值不受影响。
2. `inspect_session_token` 追加 `revoked` / `revoked_at`，`status` 仍按 `expires_at` 判定，
   宽限期内的令牌仍可用于在飞请求，只由续签入口按 `revoked` 拒绝。
3. 续签路由：终态任务直接 403；令牌已撤销 403；其余沿用 `valid` / `expired` 判定并保留
   过期未轮换令牌的自愈路径。
4. 引擎同步：终态任务在读取任务行后直接返回空串，不轮换不写库。
5. 失败分类：`classify_session_token_failure` 在回退 `SNAPSHOT_EXPIRED` 前消费 `revoked`，
   已撤销令牌（过期后）返回 `TOKEN_REVOKED_OR_TASK_FINISHED`；valid 令牌（含宽限期）语义不变。

## 决策记录

- 拒绝语义复用 `TOKEN_REVOKED_OR_TASK_FINISHED` 及其 `action` / `message` 口径，与
  A2A 鉴权入口一致。
- 撤销标记独立暴露而不改写 `status`，避免宽限期语义变化影响既有鉴权路径。

## 验证

- `python3 -m pytest tests/runtime/test_issue_8153_token_renew_terminal.py -q`
- `python3 -m pytest tests/runtime/test_issue_5248_token_renew_and_handoff.py tests/runtime/test_issue_6562_leak_guard.py tests/runtime/test_issue_7006_requeue_token_reissue.py -q`
