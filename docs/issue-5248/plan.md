# Issue #5248 方案设计（Plan）

## T1 令牌执行期自愈 + 续签端点
- `auth_token.inspect_session_token` 暴露 `expires_at`（不改变 valid/expired 主语义）。
- `service.py`：
  - `_SESSION_TOKEN_RENEW_WINDOW`（默认 900s，env 可覆盖）+ `_session_token_remaining`。
  - `sync_task_session_token(task_id, force=False, renew_window=0)`：快照 token 有效但剩余 TTL
    不足窗口时主动轮换并回写 `env_extra`；`force=True` 总是轮换。
  - `renew_task_session_token(task_id, force=True)`：续签入口，返回 token/expires_at。
  - `session_token_for_execution` 与 claim 走主动续签窗口；claim 过期短路改为
    `_get_task_token` 兜底续取，不再注入空串。
- 新端点 `POST /api/tasks/{task_id}/token/renew`：接受有效 tk_、已过期但未轮换的 tk_
  （握有原凭据即证明会话），或托管仓库的 JWT/API Key；只轮换 token + 回写快照，
  不改任务状态。

## T2 引擎重启续跑强制重铸
- `runtime_recover_orphans` 把 orphan 任务回炉为 `queued` 后，对 `recovered` 任务逐个
  `sync_task_session_token(force=True)`，复用既有 token 重签发原语（与
  `cascade_resume.revive_and_reissue` 同源），不沿用旧进程 token。

## T3 已完成节点轻量交棒
- `TaskSelfCompleteBody.next_hop`：机器可执行的下游意图。
- `_dispatch_next_hop`：复用 `_create_auto_advance_a2a` 建/派 a2a_event，幂等键
  `auto:{task_id}:{hop}`；显式 hop 偏离场景 next 时用最小 transition 兜底。
  - cancelled 且工作已完成（自报/结构化产出）→ 轻量交棒，不复活/不重跑本节点。
  - 正常自报首次成功/迟报补挂成功 → 派发 next_hop。
  - `append_event` 撞幂等键（seq<0）→ 命中既有事件，不重复落产物。
- `a2a_redo_event`：源事件 status 放宽为 `completed`/`cancelled`，保留归属与幂等校验。
- `webhook.a2a_endpoint` 取消门禁：`issue_cancelled_recoverable` 之外，增加
  `cascade_resume.node_work_completed(source_seq)`（completed / 结构化产出 / 回填真实结论），
  允许已完成节点继续交棒；`report_missing_synthesized` 补偿文案不算完成。

## T4 回归测试
- `tests/runtime/test_issue_5248_token_renew_and_handoff.py` 覆盖：即将过期主动轮换、
  有效期充足不轮换、过期 token 续签端点自愈、跨任务续签 403、orphan 回炉强制重铸、
  cancelled 已完成节点 next_hop 交棒（不复活任务）、幂等不重复落事件、a2a-redo 允许
  cancelled 源、synthesized 文案不算完成。