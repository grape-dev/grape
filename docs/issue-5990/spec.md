# Spec: Issue #5990 — a2a handoff 平台/VCS 状态漂移判定与恢复

## Objective
修复 `a2a handoff` 预校验在平台 `issue.status` 与 VCS Issue `state` 不一致时的误判：
真实关闭必须平台与 VCS 均为关闭；平台已终态但 VCS 仍 open 时按「状态漂移」处理，
错误回显双态并给出可执行的恢复/重发路径。

## Behavior
| 平台 status | VCS state | code | 行为 |
|---|---|---|---|
| `cancelled` / `canceled` | `closed` | `issue_closed` | 真实关闭，拒绝派发 |
| `cancelled` / `canceled` | `open` | `task_cancelled` | 状态漂移；`drift=true`、`recoverable=true`，`force=true` 可重发 |
| `completed` / `done` / `closed` | `closed` | `issue_closed` | 真实关闭，拒绝派发 |
| `completed` / `done` / `closed` | `open` | `issue_status_drift` | 状态漂移；`drift=true`、`recoverable=true`，`force=true` 可重发 |
| 非终态 | `closed` | `issue_closed` | VCS 权威关闭 |
| 任意 | `unknown` | 按平台状态 | VCS 不可读时保持 fail-open；平台终态仍按原码拦截 |

手写失败响应固定回填 `platform_status` / `vcs_state` / `platform_stage` / `drift` /
`recoverable`，可读 message 同时包含 `platform_status=...` 与 `vcs_state=...`。
真实关闭与漂移通过 `drift`/`recoverable`/`issue_state` 与错误码区分。

## Recovery
- 平台 `cancelled`（或 completed）且 VCS open：
  - Agent 侧：`grape a2a handoff ... --force`（body/payload `force=true`）只越过漂移门禁并重发；
  - 用户侧：`grape issues resume`（cancelled/failed）或 `grape issues reopen`（completed）
    先恢复平台任务，再重新交办。
- 真实关闭（平台与 VCS 均 closed）：`force=true` **不可越过**，必须先 reopen VCS Issue。
- `force` 已由服务端写 `a2a_force_handoff` 审计，恢复动作保留可追溯性。

## Read-only consistency check
`GET /api/issues/{issue_id}/status?include_consistency=true` 在既有状态响应上追加
`state_consistency`（无写副作用）：

```json
{
  "platform_status": "cancelled",
  "platform_stage": "coding",
  "vcs_state": "open",
  "platform_closed": true,
  "vcs_closed": false,
  "drift": true,
  "recoverable": true,
  "consistent": false,
  "verdict": "drift_recoverable",
  "guidance": "平台已终态但 VCS Issue 仍 open（状态漂移）；可用 ... force=true ..."
}
```

默认不带 `include_consistency=true` 时不读取 VCS，保持既有轮询性能与契约字段。

## Acceptance
- [x] handoff 预校验失败错误信息包含平台 status 与 VCS state；
- [x] 漂移场景存在可执行恢复/重发路径（force=true / resume / reopen）并有文档；
- [x] 真实关闭与漂移在行为与提示上可区分；
- [x] 提供只读一致性校验接口；
- [x] 现有测试通过，新增场景测试覆盖。
