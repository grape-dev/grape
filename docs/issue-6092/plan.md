# Issue #6092 Plan — 实现方案

> 存档说明：本文引用的 `auto_handoff.py` 与 `test_issue_6092_auto_handoff.py` 已由 PR #3304 删除，仅作历史记录。


## A 自动交办

新增 `src/domains/runtime/auto_handoff.py`：

1. 复用 `handoff_guard.resolve_node/_obligation_of` 解析 `node.next` 下游节点（与收尾判定同源）。
2. 幂等键 `issue:{ident}:auto-handoff:{target_agent}`，先查幂等键与源事件之后的同目标 a2a_event。
3. 复用 `append_guarded_a2a_event` 原子落库（门禁复查 + 事件写入）。
4. 复用 `_scene_pool_gate` + `pick_engine` + `_enqueue_pipeline_task` 派发（场景 skill / 引擎池门禁与主链一致）。
5. 失败：`_fail_event(code=auto_handoff_*)` 留痕；不阻断收尾，由 `handoff_guard` 续跑/升级告警兜底。
6. 集成点：`service.finalize_by_stream_end` 在 `check_task_handoff=MISSING` 时先尝试自动交办；成功则跳过续跑/告警。

留痕：`handoff_guard.HANDOFF_AUTO`（dispatched/idempotent/failed + target + seq + reason）。

## B 建单路由

新增 `src/domains/runtime/task_type_routing.py`：

- 前缀 → 必要节点：`deploy-verify/release→sre`，`fix→coding`。
- `check_scene_for_task`：显式场景缺必要节点 → 400 `task_type_scene_mismatch` + `suggested_scenes`。
- `select_scene_for_task`：自动路由（vod-auto/仓库默认）不满足时改派到满足节点链的仓库场景；无候选保留原路由并告警。
- `route_echo`：建单响应回显实际 scene/节点链/约束判定。

## C 场景健康标记

`scenes.list_scenes_market` 对 `scope=repo` 的已应用场景调用既有 `_scene_engine_status`，回显 `health.all_offline/offline_nodes/selector_dead_nodes/degraded`；探测失败降级不阻断列表。scene-market 增加「仓库场景」作用域入口，`scope=repo` 时携带当前仓库 `repo=` 拉取，使健康徽标真正落到已渲染卡片；无仓库上下文时前端提示先选仓、后端 fail-closed 返回空，避免跨仓列表。

## 换场景

沿用 `POST /api/issues/{id}/handoff`（`_cross_pipeline_handoff`）：保留 Issue 编号与上下文，切换目标场景而非废弃重建。

## 测试

- `tests/runtime/test_issue_6092_task_type_routing.py`
- `tests/runtime/test_issue_6092_auto_handoff.py`
- `tests/mgmt/test_issue_6092_scene_market_health.py`
- 回归：handoff_guard / 5425 resume / pipeline handoff / repogit / 3482 / 2245。