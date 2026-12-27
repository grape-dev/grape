# Spec: Issue #7616 — issues pipeline 段状态以 events.status 为唯一权威

> **敏感信息声明**：本文不含真实 IP/域名/密码/账号/令牌（一律 `<xxx>` 占位；仓库名用 `<owner>/<repo>`）。

> Target Branch: weekly-mys

## Objective
让 `issues pipeline` 出参 `segments[].status` 与 events 表权威状态（`events detail` 的 status）
一致，并为每段补 `status_source`/`as_of` 以便下游识别来源与新鲜度。

## In Scope
- `segments[].status` 由对应 seq 的 `events.status` 唯一权威派生；事件进入终态
  （completed/failed/skipped）后下一次 pipeline 请求即刷新对应段。
- `segments[]` 补段级 `status_source`（live 段为 `events.status`，无 live 对应的归档历史段为
  `archive`）与段级 `as_of`（与顶层 `as_of` 同源）；live status 为空不覆盖归档状态，该段保留
  archive 状态并标 `status_source=archive`。
- 纳入 seq=289965（`<owner>/<repo> #198`）回归样本，覆盖终态刷新与快照残留两类场景。

## Out of Scope
- 不改 events 表写入路径与终态语义。
- 不改 `issues detail` 的 events/latest_event 口径。
- 不改 issue 节点防重复 A2A 判定算法本身。

## Acceptance Criteria
- [ ] 事件进入终态后，同 seq 的 `segments[].status` 在下一次 pipeline 请求即与 `events detail` 一致。
- [ ] `segments[]` 携带 `status_source` 与段级 `as_of`（与顶层 `as_of` 同源）。
- [ ] 复现样本 seq=289965 段状态与 events 同为 completed；archive 快照残留不覆盖 live 终态。
- [ ] 既有测试通过，新增回归覆盖终态刷新与快照残留。