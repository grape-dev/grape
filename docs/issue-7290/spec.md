# Issue #7290 — target_base_sha_unresolved 派发阻断 + 同 Issue 派发互斥

## 目标
派发卡片目标基线无法解析（`target_base_sha_unresolved`）时不再静默派发；同一 Issue
同时最多一个 coding 会话。阻断/跳过结果可追溯，重派单会话，常规路径不变。

## 范围
- 派发入口（`run_a2a_dispatch`）在 `apply_a2a_sha_authority` 之后加双闸：
  1. 基线快照闸：**coding 建 PR 卡**卡片 unresolved 且无可用 sha → fail-closed，落
     failed + 原因码，不建会话；
  2. 同 Issue 派发互斥：**原子租约**（`event_active_guard` 的
     `(repo_key, issue_id, agent_type)` 唯一键，coding 阶段）已被其它在跑 coding
     派发占用 → `skipped=duplicate_dispatch_inflight` 并指向在跑事件 seq。租约在
     建会话前抢占、事件终态时释放；不再用事件状态 + seq 先后来判定，乱序/补派两路
     都能看到对方。
- `handoff_guard` 增加 `target_base_sha_unresolved` 拒绝分支（同 `node_unresolved`）。
- 阻断/跳过结果写失败/跳过事件与结构化日志，禁止被兜底吞成 `status=ok`。

## 闸门边界（刻意取舍）
- **基线闸仅对 coding 建 PR 卡生效**：qa/issue/vod 不产出 PR，其 base 解析失败会被
  拦下正常移交，故按 agent 收窄到 coding。
- **只拦「已声明基线却解析失败」**：`vcs_unreachable` / `target_branch_not_found` /
  `repo_not_found` 等表示目标分支已知但 sha 取不到，属本闸对象；
  `target_branch_unresolved` 表示卡片没有声明目标分支（默认分支只作候选提示，见
  `resolve_target_base_sha`），是无快照卡片，交下游 non_ff 按缺快照告警，不在此硬拦。
- **既有快照 + 本次刷新失败**按「有可用 sha」放行（Spec 验收字面）。
- **force / 人工重派（reissue）** 越过租约，属人工覆盖；**不计入「≤1 会话」验收**，
  该验收只约束自动派发路径。
- **解析器 build 异常 / no_info**（`apply_a2a_sha_authority` 两处 `return {}`）保持
  fail-open：解析器自身故障不得停摆全量派发，卡片无快照时下游 non_ff 已按缺快照
  告警；此路径不补标 unresolved。

## 非范围
- 不改 coding 侧分支守卫/push 冲突处理（#7293/#7295）。
- 不改场景/节点编排规则。
- 不回溯清理历史双会话数据。

## 验收
- unresolved 场景同 Issue 并发 coding 会话数 ≤ 1（自动路径；force/reissue 人工覆盖除外）；
- 原因码 `target_base_sha_unresolved` / `duplicate_dispatch_inflight` 可告警可追溯；
- 基线重新解析成功后重派只产生单会话；
- 常规可解析路径行为不变，既有派发单测全绿。