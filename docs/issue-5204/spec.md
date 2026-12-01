# Spec: Issue #5204 — PR head 分支删除重建后 MR 元数据不刷新

## 目标
PR head 同名分支被删除后重建并推送新提交时，平台侧 MR 元数据（head.sha /
diff / commits / mergeable）应随远端 tip 自动重解析，无需人工 close→open。

## 现状
- `pulls get` 直接透传 provider，未校验 head.sha 与远端 head 分支 tip 是否一致。
- provider 对同名分支删除重建后可能返回旧快照（实测 head.sha=f9cc220 vs tip=92f0e9d）。
- push 事件已归一（`event_types.PUSH`），但未用于 MR head 重解析；无显式 refresh 入口。

## 范围
- push 事件到达记录被推送分支的权威 tip；`pulls get` / `pulls files` 据此与远端
  分支 tip 比对，失配即重解析并返回显式 stale 告警（不再静默返回旧快照）。
- `pulls files` 在 head 失配时按 compare 重新取 diff，无法取到则保留 provider 结果
  并显式标注 `diff_refreshed=false`。
- 新增非破坏性显式 `pulls refresh` 入口，重解析 head 并重算 merge_readiness。
- 文档注明分支重建后的重解析触发条件。

## 非目标
- 不改变既有 PR 卡片投影与事件路由语义；不改造各 VCS 平台自身行为。
- 不改动 PR 合并策略与审批规则；不删除/改变既有响应字段语义（只新增）。

## 验收
- [x] 同名 head 分支删除重建 push 后，`pulls get` 的 head.sha 等于远端 tip。
- [x] 同场景 `pulls files` 返回新 diff 与新提交（compare 兜底）并携带告警。
- [x] head 分支不存在或 sha 失配时返回可识别告警字段。
- [x] 常规追加提交 / force-push / head 一致时不误标、响应契约不变。
- [x] 现有测试通过，新增 push 重解析、失效告警、显式 refresh 测试。