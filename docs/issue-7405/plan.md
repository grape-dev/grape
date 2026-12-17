# Issue #7405 方案设计

## 1. reason 派生（单一原语）

`src/api/event_scope_reason.py`

```
derive_deny_reason(repo_key) -> str
  ├─ issue_poll_breaker.repo_unreachable(repo_key)  → repo_unavailable   （终态）
  ├─ is_repo_hosted(owner, repo) is False           → repo_unbound       （终态）
  └─ 其它                                            → event_scope_denied（可重试）

deny_fields(repo_key) -> dict   # code / reason / error_code / retryable /
                                # owner_hint / repo / message / failure_layer / recovery
```

- 只读平台侧事实：仓级台账（30s 进程缓存）+ 托管登记（30s 进程缓存），不逐请求探测上游。
- 不看调用方凭据：调用方看不到仓库不构成「仓库不存在」事实（#6814 铁律）。
- `failure_layer=repo_scope` 沿用 `credential_errors.auth_failure_fields`；终态 reason 的
  `recovery` 覆盖成对应单一处置（换会话仓对「仓库不可达」是无效指引）。

## 2. 四个读入口共用出口

| 入口 | 改动 |
|---|---|
| `/{owner}/{repo}/{number}`（detail） | 原 `_enforce_session_repo_scope` 改为抛 `_session_scope_denied(repo_keys)` |
| `/{owner}/{repo}/{number}/events` | 同上（原调用点不变） |
| `/{owner}/{repo}/{number}/pipeline` | **新增守卫调用**（此前未过守卫，口径分裂） |
| `/{issue_id}/status` | 按台账行 `repo_key` 调用同一守卫（路径参数是内部 id） |
| `/{owner}/{repo}`（repo 级 events 列表） | 同一 `deny_fields`，不再自写 detail |

放行判据（会话仓 ∪ 场景关联仓）、`GRAPE_SESSION_REPO_SCOPE` 开关、fail-closed 行为均不变。

## 3. 403 分支入仓级负缓存

`issue_poll_breaker`：

- 新增状态 `vcs_unreachable`（与 `vcs_missing` 共用一份台账、同一组退避档位与短路闸）；
- `note_permanent_failure(credential=CREDENTIAL_REPO, 403)`：先按 `_throttle_note`（30s）
  去抖、再按 `_probe_due` 到点做一次 `/repos` 探测；**探测确认 missing 才写台账**
  （归档特征 `repo_archive.classify` 只进告警文案），探测 exists 则清账并重新武装告警，
  否则退回既有调用方键退避（401/422 一律不探测）；
- 台账只写 `managed_repos` 现有 8 个 VCS 列：不可达成因由 `vcs_probe_result`
  （missing）+ `vcs_last_error_code`（403）经 `unreachable_reason` 派生，停用态由
  `vcs_fail_count >= 阈值` 派生——不新增列、不做迁移；
- 退避 = `backoff_seconds(fail_count)`（300/900/3600）；`fail_count >= 5`
  （env `GRAPE_REPO_UNREACHABLE_DISABLE_THRESHOLD`）→ 清空 `vcs_next_probe_at` 停用并
  输出**一条**汇总 `log.error`（`_UNREACHABLE_ALERTED` 按仓去重，恢复/重置后重新武装）；
- `allow_read` / `blocked`：`vcs_missing` 与 `vcs_unreachable` 同口径短路；停用态永久短路
  （不再放行探测 → 403 空转归零），恢复走 `reset()`（停用期无读，无 200 回写路径）；
- `note_recovery` / `reset` / 探测 exists：清负缓存并重新武装告警（清零 `vcs_fail_count`
  即解除停用，无需额外列）。

`event_pipeline._vcs_get_issue`：403 分支把 `repo_archive.classify` 的归档特征作为
`archive_reason` 传进 `note_permanent_failure`（只进告警文案）；命中仓级台账后，后续
同仓读在熔断层被短路（0 上游），
返回语义保持既有 fail-open（`unknown`）。

## 4. 任务超阈值收敛

`src/domains/runtime/vcs/unreachable_task_convergence.py::sweep_unreachable_repo_tasks_once`

- 选行：`agent_tasks.status IN (dispatched, running)` ∧ `started_at`（缺失回退
  `created_at`）超阈值 ∧ `issue_poll_breaker.repo_unreachable(repo_key)`；`queued` 是
  待执行状态，`fail_task` 对其早退，不入选行集合；
- warn 档（默认）：按仓汇总 `log.warning`，不改状态；
- enforce 档（`GRAPE_UNREACHABLE_TASK_ENFORCE=1`）：`fail_task(..., error_code="REPO_UNREACHABLE")`
  → **读回任务状态确认已进 failed** → 计数 + `record_terminal_receipt` +
  `notify_node_failure` 通知归属人（未进终态不计数、不通知）；
- 阈值 `GRAPE_UNREACHABLE_TASK_FAIL_HOURS`（默认 24）；已终态任务不在选行集合，重复执行幂等；
- 挂载点：`cleanup.sweep_tasks_loop` / `sweep_tasks_once`（与 queue_starve 同层）。

## 5. 风险与取舍

| 风险 | 处置 |
|---|---|
| 仅无权限被误判为不可达 → 误杀任务 | 仓级台账只由平台仓储凭据 + `/repos` 探测确认写入；reason 缺失一律 `event_scope_denied`；任务默认 warn |
| 多入口 reason 漂移 | 单一派生原语 + 四入口一致性用例 |
| 停用后需人工恢复 | `reset()` 清零 `vcs_fail_count` 解除停用，并在告警里写明 |
| 403 探测放大上游 | 探测受 30s 去抖 + 退避档位双重限制，最多 1 次/档位 |

## 6. 测试 seam

- 原语层：`derive_deny_reason` / `deny_fields`（三分支 + 终态字段）。
- 路由层：TestClient + 依赖覆盖，四入口同 (token, target) 同 reason。
- 台账层：`note_permanent_failure` 的探测门/退避阶梯/停用单告警/恢复。
- 收敛层：warn/enforce/幂等/阈值 env。