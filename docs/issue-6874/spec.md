# Spec: Issue #6874 — 派发 target_base_sha_unresolved 时缺少可解析的基线来源

> 承接 Issue Agent 已发布的 Spec（评论 210294194，基线修正见评论 210297395）。
> 本文件是 Coding 落地的实现口径，不改变原 Spec 的目标与验收标准。

## Objective

- 派发卡片在目标 base 可解析时携带 `target_base_ref` + `target_base_sha` + `source` + `at`；
  无法解析时携带 `target_base_ref`（候选分支，如仓库默认分支）与显式错误码，下游无需
  从在途 PR 元数据反推基线。
- 同一 Issue 已有 open PR 时，派发卡片直接使用该 PR 的 `base.ref` / `base.sha`。
- base 命中后回写并清除 `target_base_sha_unresolved` / `target_base_sha_error`，事件详情
  与真实解析状态一致。
- `POST /api/a2a/base-sha/resolve` 在默认运行侧 base_url（worker 进程）可达。

## 现状与根因

- 解析链已存在：`resolve_target_base_sha()`、`resolved_snapshot_fields()` 与契约字段。
- `build_sha_authority_payload()` 在「有 PR 但 `pulls.get` 未返回 `base.sha`」时，
  仅当调用方注入 `branch_resolver` 才回退目标分支 tip；普通派发不注入，卡片被标
  `target_base_sha_unresolved`，即使 PR 已给出 `base.ref` 或历史卡片已有快照。
- 建 PR 卡（`pr_number=0`）在场景未配置 work branch 时不预检同 Issue 的 open PR，
  唯一可解析来源（在途 PR 的 base）被忽略。
- `a2a/base-sha` 路由只挂在 mgmt/event 进程，worker 进程未挂载；agent 默认运行侧
  base_url 指向 worker 时该只读入口不可达。

## Scope

### In Scope

- `src/domains/runtime/engine/a2a_sha_authority.py`：解析优先级加入同 Issue open PR；
  PR base.sha 缺失时始终回退目标分支 tip（不再依赖调用方注入 resolver）；失败态保留
  候选 `target_base_ref`。
- `src/domains/runtime/engine/repogit.py`：新增按 Issue 扫描 open PR 并取 base 的只读
  解析器，以及默认分支候选解析器。
- `src/kernel/sha_snapshot.py`：新增 open PR 来源常量。
- `src/api/a2a_dispatch.py`：派发装配传入 Issue 锚点与 open PR 解析器；已有快照时不再
  因本轮刷新失败残留 unresolved。
- `src/domains/runtime/routes/webhook.py`：base-sha 只读入口同样预检 open PR 与候选分支。
- `src/api/grape_worker_server.py`：worker 进程挂载 base-sha 只读路由。
- `contracts/a2a_handoff.schema.json`：unresolved 失败态要求携带 `target_base_ref` 与
  `target_base_sha_error`。

### Out of Scope

- 不改 non_ff / conflict 判定算法；不改 PR 订阅触发规则；不做部署侧 DNS / 网关改造。

## Acceptance Criteria

- 目标 base 解析成功：卡片含 `target_base_ref` / `target_base_sha` / `target_base_sha_source`
  / `target_base_sha_at`。
- 解析失败：卡片含非空 `target_base_ref` 候选与 `target_base_sha_error`，且不回落实时 tip。
- 同 Issue 存在 open PR：解析优先采用其 `base.sha` / `base.ref`。
- 已解析出快照后事件详情不再残留 `target_base_sha_unresolved` / `target_base_sha_error`。
- worker 进程路由表包含 `POST /api/a2a/base-sha/resolve`。
- 无 PR + 分支存在、无 PR + 分支缺失、有 open PR 三态均有测试断言；现有测试通过。

## Risks & Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| open PR 扫描多一次 VCS 调用 | Low | 仅在无显式 PR 且带 Issue 锚点时扫描；无 token 时快速返回 |
| open PR 的 base 与场景 work branch 不同 | Med | 按 Spec 以 open PR base 为准，并保留 `source=open_pr:base.sha` 供审计 |
| worker 挂载 webhook 路由引入额外依赖 | Low | 仅 `include_selected` 挂载 base-sha 单条只读路由 |