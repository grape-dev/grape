# Plan: Issue #6609

## 落点

- `src/kernel/sha_snapshot.py`：新增 branch_tip / existing_snapshot 来源常量、显式
  错误码与 `resolved_snapshot_fields()`（命中后同时清除 unresolved/error）。
- `src/domains/runtime/engine/repogit.py`：新增 `resolve_branch_tip_sha()`——只读
  `git ls-remote refs/heads/<branch>`，返回 sha 或显式错误码，不回落默认分支。
- `src/domains/runtime/engine/a2a_sha_authority.py`：新增
  `resolve_target_base_sha()` 统一解析优先级；`build_sha_authority_payload()` 在
  `pr_number=0` 且 `capture_base` 时不再短路，改走解析入口；事件回显补充
  unresolved/error。
- `src/api/a2a_dispatch.py`：`pr_number=0` 派发按显式/场景目标分支解析 base；
  历史 unresolved 命中刷新后标记 `base_sha_redispatched=true` 并清空错误码；
  任务 env 覆盖为最新快照；纯空载荷保持 skipped。
- `src/domains/runtime/routes/webhook.py`：新增
  `POST /api/a2a/base-sha/resolve`，按 issue/pr/event_seq 定位最近 a2a 事件并回写快照。
- `contracts/a2a_handoff.schema.json` / `contracts/required_operations.json`：
  暴露 base sha 请求字段与解析操作。

## 关键决策

| 决策 | 选择 | 理由 |
|------|------|------|
| pr_number=0 解析 | 目标分支 tip → 已有快照 | 无 PR 时唯一确定性来源 |
| 目标分支 | 显式字段 → 场景 work_branch | 不猜默认分支，缺失即显式错误 |
| 失败 | 显式错误码 + unresolved | 可判定、可记录、可重试 |
| 自动重派 | 当前派发使用刷新快照 + 标记 | 复用 #5514，不新建重复活跃事件 |
| 回写入口 | 新增 a2a 解析端点 | Agent 侧无需 `git ls-remote` 手工推断 |

## 测试

`tests/runtime/test_issue_6609_base_sha_resolve.py`：branch tip 解析、优先级、
显式错误码、pr_number=0 派发解析、unresolved 刷新重派与清空、纯空载荷保持 skipped、
事件回显闭环。