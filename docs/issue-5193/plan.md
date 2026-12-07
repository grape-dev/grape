# Plan: Issue #5193

## 根因
- `RepoKeyResolution.resolve` 是 status / handoff 共用的纯 managed_repos 解析。
- handoff 在解析失败后走 `probe_key` + 可达性回退（`_a2a_repo_fallback_check`）并落事件；
  事件以候选键 `repo_key` 落库。但 status 在 managed_repos 未命中时直接返回
  `A2A_TARGET_NOT_MANAGED`，不认「已受理事件」这一正向证据 → 两侧判定分叉。

## 方案
1. `event_store.find_accepted_a2a_repo_key(repo_keys)`：在归一候选键中查已有**被受理**
   a2a 事件，命中返回实际落库键。拒绝词表从 kernel 单一终态词表
   （`TERMINAL_TASK_STATUSES`）派生并补齐 events 域别名 `timeout`/`skipped`
   （`timeout_failed` 只是 `agent_tasks` 词表，不是 `events.status` 枚举值），
   避免漏掉 `timeout` 把超时事件误当受理证据。
2. `a2a_repo_scope.resolve_a2a_target(repository)`：managed/explicit 命中 → 成功；否则以
   受理事件为证据（`resolution_source=a2a_event_evidence`）→ 成功；皆无 → 未解析。
   `resolve_a2a_repo_scope` 降为 legacy 别名，直接委托 `resolve_a2a_target`，杜绝双入口分叉。
3. `webhook._resolve_a2a_repo_scope` 改调 `resolve_a2a_target`，status / handoff 同一入口。
4. handoff 的 `_repo_unregistered` 门禁**不做事件证据旁路**：受理证据只用于读侧 status；
   写侧 handoff 仍要求实时可达性探测，避免已下线/移除仓库凭历史事件继续被受理新交办。

## 鉴权边界（Issue #5193 复审澄清）
- 受理事件证据命中的通常是「未落 `managed_repos` 行但 handoff 已受理」的仓库，它不属于
  任何用户的托管列表。因此「同一 repository status 可查到交办事件」**有意限定在
  会话/bot 通道**（携带该仓库 repo 作用域 token 的执行侧）。
- JWT/API-Key 用户级身份仍按 `get_managed_repos` 归属校验并返回 403 `repo_forbidden`；
  否则任意登录用户凭 owner/repo 猜键即可读取未注册仓库历史交接（跨租户信息泄露）。
- 见测试 `test_status_real_jwt_channel_still_requires_managed_repo`（真实鉴权分支，非打桩绕过）。

## 兼容性
- 错误码语义不变（未托管仍 `A2A_TARGET_NOT_MANAGED`，读口异常仍 `A2A_MANAGED_LOOKUP_FAILED`）。
- 错误体继续携带 `attempted_keys`（候选键单一来源）。