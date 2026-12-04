# Issue #5978 — 关闭「参与广播」后，显式指定引擎实例仍需可调度

> 来源：Issue #5978 Spec 评论（Issue Agent，2026-12-04）。本文为开发落地的实现版说明。

## 需求

`agent_runtimes.broadcast_enabled=0`（#5326）只应排除**无约束的全量广播**这一条调度路径。
显式圈定引擎实例（场景/节点绑定单选、多选）与 Chat 指定引擎（具备 chat/all 角色）在关闭
广播后仍必须能被认领执行。

## 缺陷链路

1. 派发侧 plugin 模式 `pick_engine` 恒返回 `0`，场景绑定的引擎集合写入
   `agent_tasks.pool_engine_ids`（`engine_select.get_scene_pool_engine_ids`）；
2. 认领侧 `_runtime_broadcast_enabled=0` 时 `claim` 只放行 `runtime_id=?`、`claim_by_tag`
   整段跳过池任务；
3. 两者叠加：`runtime_id=0 + pool_engine_ids=[a,b]` 的显式集合任务在关闭广播后无人认领，
   900s 后按 `unclaimed` 判死。

## 方案

在任务行上显式区分「显式引擎集合」与「广播」：新增 `agent_tasks.pool_explicit`
（`INTEGER DEFAULT 0`，存量行 0 = 保持 #5326 现状）。

- 派发侧：`engine_select.resolve_pool_explicit` 单点推导。场景池门禁
  （`_scene_pool_gate`）产出的非空池、`source=directed` 定向、Chat 指定引擎 → 1；
  无绑定广播、`source=auto` 自动选择、selector 池 → 0。
- 认领侧：`claim` 广播关闭分支在定向任务外追加
  `runtime_id=0 AND pool_agent_type!='' AND pool_explicit=1` 的池任务（锁内仍校验
  `runtime_id ∈ pool_engine_ids`）；`claim_by_tag` 候选枚举在关闭广播时按
  `pool_explicit=1` 收窄，不再整段跳过。
- 重派：`_build_enqueue_kwargs` 沿用旧任务标记；场景权威重读出的新池标记为显式。
- 判死归因：显式集合失败文案指向「指定引擎集合不可用」，与 #5935 口径对齐。

## 验收

见 Issue Spec 的 Acceptance Criteria（AC1–AC8），测试见
`tests/runtime/test_issue_5978_pool_explicit.py`。