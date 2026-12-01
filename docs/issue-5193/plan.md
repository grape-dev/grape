# Plan: Issue #5193

## 根因
- `RepoKeyResolution.resolve` 是 status / handoff 共用的纯 managed_repos 解析。
- handoff 在解析失败后走 `probe_key` + 可达性回退（`_a2a_repo_fallback_check`）并落事件；
  事件以候选键 `repo_key` 落库。但 status 在 managed_repos 未命中时直接返回
  `A2A_TARGET_NOT_MANAGED`，不认「已受理事件」这一正向证据 → 两侧判定分叉。

## 方案
1. `event_store.find_accepted_a2a_repo_key(repo_keys)`：在归一候选键中查已有**被受理**
   a2a 事件（排除 failed/skipped/cancelled/timeout_failed/blocked），命中返回实际落库键。
2. `a2a_repo_scope.resolve_a2a_target(repository)`：managed/explicit 命中 → 成功；否则以
   受理事件为证据（`resolution_source=a2a_event_evidence`）→ 成功；皆无 → 未解析。
3. `webhook._resolve_a2a_repo_scope` 改调 `resolve_a2a_target`，status / handoff 同一入口。
4. handoff 的 `_repo_unregistered` 门禁：解析来源为事件证据时视为已知目标，跳过重复外呼探测。

## 兼容性
- 错误码语义不变（未托管仍 `A2A_TARGET_NOT_MANAGED`，读口异常仍 `A2A_MANAGED_LOOKUP_FAILED`）。
- 错误体继续携带 `attempted_keys`（候选键单一来源）。