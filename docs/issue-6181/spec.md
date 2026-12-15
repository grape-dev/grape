# Issue #6181 Spec：a2a handoff 终态拒单区分平台终态与 GitCode 侧 state

- 开发基准分支：`weekly-mys`（跨流水线基线，权威）

## 目标
`POST /api/a2a`（`a2a handoff`）因 Issue 终态被拒时，错误体携带可判定的结构化语义：
平台侧终态类型（`terminal_type`）、GitCode 侧真实 state（`gitcode_state`）、两侧一致性
（`consistent`）、可恢复性（`recoverable` / `recovery_action`），并为不可恢复终态提供稳定
「忽略」错误码（`A2A_ISSUE_TERMINAL_IGNORABLE`），使自动化调用方仅凭错误体即可区分
「忽略」与「人工重开」，消除同因失败风暴（实测一轮 316 次同因失败）。

## 增量基线（不重复设计）
`weekly-mys` 上 #5357/#5990/#6047/#6102 已落地：
- `check_issue_lifecycle` 输出 `platform_status` / `vcs_state` / `drift` / `recoverable` /
  `state_source` / `platform_closed`。
- 派发门禁错误码族：`task_cancelled` / `task_failed` / `issue_closed` /
  `issue_status_drift` / `issue_closed_prematurely`，响应回填双态字段并带 `hint`。
- 漂移/取消组合有 `force=true` 逃生口；真实关闭不可越过。

本单在上述基线上做字段统一（新增 `terminal_type` / `gitcode_state` / `consistent` /
`recovery_action` / `ignorable` / `ignore_code`，保留既有布尔 `recoverable` 兼容既有消费方）、
不可恢复终态「忽略」错误码与可读渲染透出。

## 期望行为
1. 终态拒单（真实关闭 / 提前关闭）返回 `terminal_type`（`closed`/`cancelled`/`invalid`）、
   `gitcode_state`（`open`/`closed`/`unknown`）、`consistent`、`recoverable`。
2. 平台终态但 GitCode 仍 open（漂移）→ `consistent=false`、`recoverable=true`、
   `recovery_action=force_retry`，`force=true` 可重发恢复。
3. 不可恢复终态 → `ignorable=true`、`ignore_code=A2A_ISSUE_TERMINAL_IGNORABLE`、
   `recovery_action=reopen`（人工重开）或 `ignore`（invalid）；自动化可据此跳过，不 fail-closed 重试。
4. 错误文案（`message`/`hint`）显示 `terminal_type` / `gitcode_state` / `consistent`，CLI 直接渲染即可判定。

## 范围
- In Scope：`check_issue_lifecycle` / `check_issue_state_consistency` 字段扩展；webhook 拒单响应
  与留痕透出；`repo_key` 新增忽略错误码；契约/帮助文档更新。
- Out of Scope：不改变 Issue 生命周期终态判定规则；不修复 GitCode 与平台状态同步逻辑；不涉及 #5005。

## 验收标准
- [ ] 终态拒单返回体含 `terminal_type` / `gitcode_state` / `consistent` / `recoverable`。
- [ ] 错误文案区分「平台已终态」与「GitCode 仍 open 但平台未同步」。
- [ ] 不可恢复终态返回 `ignore_code=A2A_ISSUE_TERMINAL_IGNORABLE`，自动化可稳定判定忽略。
- [ ] 既有字段（`skipped`/`error_code`/`reason_code`/`recoverable` 布尔）保持不变，现有测试全通过。
- [ ] 新增测试覆盖各终态类型 × 两态一致/不一致 × 可恢复/不可恢复组合。