# Issue #7655 Spec：补偿置 cancelled 后的重新激活通道

## 目标
平台补偿把任务置为 `cancelled` 后，提供会话级（`tk_`）可执行的重新激活通道，
使 `issues awaiting-input` 不再被终态 409 卡死，取消后的执行链可自愈。

## 背景
复现链路：同一 `a2a_event` 首跑被补偿置 `cancelled` → 同事件重跑，Issue 仍
`cancelled` → `issues awaiting-input` 返回 409「需先重新激活任务」→ CLI 无可用
恢复命令 → 只能人工改状态。根因：`cancelled` 在两处被判为不可回迁终态，且
A2A 取消门禁早于幂等重放判定，同键重跑无法解除终态。

## 范围
- Issue 状态迁移矩阵新增 `cancelled → processing`，`issues reactivate`（会话级）
  可把 cancelled 需求重新激活为 processing。
- 同一幂等键的 A2A 重跑命中 cancelled 事件时，自动重新激活 Issue 并重派。
- `issues awaiting-input` 命中 cancelled 时 409 返回体给出会话可执行的
  `grape issues reactivate` 指引。
- 交付终态（PR merged + Issue closed）的 cancelled 仍拒绝回迁（`terminal_delivery_suppressed`）；
  VCS 已关闭但无 merged PR（非交付终态）的 cancelled 按 `issue_closed` 抑制，与派发门禁一致。
- 同键重放仅在旧事件属于同 Issue、同 Agent 时放行；failed/superseded 放行后同样重激活 cancelled Issue。

## 非目标
- 补偿机制本身（为何置 cancelled）。
- pending_review / failed 等其它状态的恢复语义（已由既有 #6905/#4238 覆盖）。
- 命令行子命令落地（`grape issues reactivate` 属开放能力域/CLI 侧；本仓只同步 OpenAPI）。

## 验收
- [x] 同键重跑被补偿 cancelled 的事件能解除终态并恢复执行。
- [x] `tk_` 会话 token 可调用 `POST /api/issues/{id}/reactivate` 把 cancelled 拉回 processing。
- [x] awaiting-input 在 cancelled 态的 409 携带 `grape issues reactivate` 指引，无需人工改状态。
- [x] 回归用例覆盖 cancelled 重新激活、交付终态抑制、同键重跑，既有测试通过。