# Spec: Issue #5938 — 场景绑定引擎在线却报「全部离线」

> Target Branch: `weekly-mys`

## Objective
修复场景派发将「在线且可达的绑定引擎」误判为「全部离线」的缺陷；统一派发池解析、
`engine-select-explain` 与 `/engine-status` 的引擎可见口径；失败时按阶段输出可定位原因，
并明确 `org_id` 在场景派发中的语义。

## Root Cause
Issue #1208 D11 保存端透明升格后，场景节点绑定统一落 `engine_runtime_uids` 并清空
`engine_runtime_ids`。但以下读侧仍只读 `engine_runtime_ids`：
- `pick_engine`（legacy 选引擎）
- `explain_engine_selection`（explain 的 `bound_engine_ids`）
- `scene_dispatch_failure_reason`（失败文案）

而 `get_scene_pool_engine_ids` 与 `/engine-status` 已支持 uid 池。结果：绑定在线引擎 →
explain `bound` 为空、pick 回退/失败并报「全部离线」，与 engine-status 的 reachable 互斥。

## Scope (In)
- 统一场景节点绑定读取（uids 优先、ids 回落），覆盖 pick_engine / explain / 失败诊断。
- repo_key 归一与用户个人场景兜底，消除读侧作用域候选丢失。
- 失败文案按阶段输出：`no_scene / no_node / unbound / deregistered / tag_filtered /
  heartbeat / all_offline`（含结构化诊断），并与 `/engine-status` 互证。
- 明确 `org_id` 语义：显式 id/uid 绑定按引擎身份派发，`org_id` 不作为派发过滤；
  写侧对跨组织引擎绑定显式阻止并提示。

## Scope (Out)
- 引擎注册流程改造、机器资源/装机问题。
- 引擎 uid 迁移动作。
- 前端整体改版。

## Acceptance Criteria
- 场景 1ed2a940 的节点在 `engine-select-explain` 中解析出 runtime 17936，`pool/selected` 非空。
- Issue #18 的 vod/issue 节点可正常派发。
- 失败文案可定位真实过滤阶段，且与 `/engine-status` 互证。
- `org_id` 语义明确，跨组织绑定时写侧 400 提示。
- 新增回归测试通过；现有测试通过。