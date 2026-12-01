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
- `pulls get` **先**按远端 tip 重解析 head.sha，**再**计算 `merge_readiness`；识别到
  head 重建后重新读取一次 provider 详情，provider 已重解析则采纳新 `mergeable` 等
  字段（`mergeable_source=provider_refreshed`），仍冻结则保留原值并标
  `mergeable_source=provider_snapshot_stale`。
- `pulls files` 在 head 失配时按 compare 重新取 diff，无法取到则保留 provider 结果；
  **响应 body 恒为文件数组**，失配/刷新状态走响应头，避免破坏既有数组契约。
- 新增非破坏性显式 `pulls refresh` 入口：重解析 head、重取新 tip commits（compare）、
  重算 merge_readiness；`refreshed` 仅在 head.sha 真正替换时为 true。
- 文档注明分支重建后的重解析触发条件。

## 非目标
- 不改变既有 PR 卡片投影与事件路由语义；不改造各 VCS 平台自身行为。
- 不改动 PR 合并策略与审批规则；不删除/改变既有响应字段语义（只新增）。

## 收敛说明（provider 专有字段）
- `mergeable`/`can_merge_check` 是 provider 内部字段，本地无法脱离 provider 重算；
  grape 侧只能在新 tip 被确认后触发一次 provider 重读并显式标注来源，不能在
  provider 仍冻结快照时伪造“已按新 tip 重算”。因此该项以“重读 + `mergeable_source`
  标注 + stale 告警 + `pulls refresh` 兜底”收敛，而非本地强制改写 mergeable。
- `commits` 无独立 PR-commits 端点；`refresh` 在 head 重建时通过 `compare` 返回新 tip
  提交列表（`commits_refreshed`）；常规读取仍可按 `commits?sha=<head_ref>` 取分支提交。

## 验收
- [x] 同名 head 分支删除重建 push 后，`pulls get` 的 head.sha 等于远端 tip。
- [x] `pulls get` 的 merge_readiness 在 head 重解析之后计算；provider 重解析后采纳新
      mergeable（`mergeable_source` 可区分）。
- [x] 同场景 `pulls files` 返回新 diff（compare 兜底），响应头携带 stale/diff_refreshed。
- [x] `pulls refresh` 返回新 tip commits（`commits_refreshed=true`）。
- [x] head 分支不存在或 sha 失配时返回可识别告警字段；`refreshed` 不误报 true。
- [x] 常规追加提交 / force-push / head 一致时不误标、响应契约（数组）不变。
- [x] 现有测试通过，新增 push 重解析、失效告警、显式 refresh 测试。