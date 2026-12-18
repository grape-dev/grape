# Plan: Issue #6892 — 移交收口 + 同单在途互斥

## 1. 移交收口（`_cross_pipeline_handoff`）

- 在刷新 `issue_state.scene_id` 为目标场景**之前**确定源场景：以发起移交的事件
  `source_seq` 所在场景为准，事件不可解析时回退 `get_issue_bound_scene`（不回退仓库
  默认场景，避免把默认场景误当源场景）。
- 收口与目标 `a2a_event` 落库在**同一事务**内完成（`append_event(on_insert=...)`）：
  目标事件提交时源场景在途 issue 节点已迁移为 `superseded`，派发前不再有双节点窗口。
  - 只处理 `agent_type='issue'` 的节点：在途态 running/dispatched/queued 与异常终止态
    failed/cancelled/skipped；`completed` 不覆盖。跨流水线重复的正是同单 issue 节点，
    不收口 PR 评审/评论等非 issue 任务（避免误伤）。
  - 单事务内迁移 status/payload（`handed_off*` 去向）+ 释放 `event_active_guard`；
    不触发排队 drain。被排除的只有本次新建的目标事件；发起收口的源节点不再被排除，
    由同一事务收口，后续 failed/skipped 不残留。
  - 收口抛异常 → 整个事务回滚（目标事件不落库、源节点不变），「收口失败则移交整体回滚」。
- 派发失败/被拒（`failed`/`rejected`）时用收口快照 `reopen_handed_off_events` 还原源节点
  （状态/payload/result/completed_at/阶段守卫），保持源场景可重试——移交失败不收口。

## 2. 同单在途互斥（`append_guarded_a2a_event`）

- 目标 `agent='issue'` 时，派发前查询同 Issue 任意场景的在途 issue 节点
  （`agent_type='issue'` + running/dispatched/queued）。
- 命中 → 复用 `cross_channel_active` 形态返回（409 + `existing_seq` + queue 提示），
  同时写 `event_skipped`（reason=`issue_node_inflight_mutex`）留痕。
- 旧节点终态（completed/failed/cancelled/superseded）→ 不命中，正常重派。
- 查询失败 fail-open 放行；真正的原子互斥由 `claim_stage_guard`（同单同阶段唯一约束）
  承担，此查询负责补漏与结构化留痕。

## 3. 测试（端到端）

`tests/runtime/test_issue_6892_handoff_inflight_close.py`，走真实 `POST /api/a2a` 路由 +
真实 `run_a2a_dispatch`（仅替换引擎选择/入队外设）：

- 移交由源在途 issue 节点自身发起 → 源节点收口、同单在途 issue 节点数为 1。
- 旧的 failed issue 节点同样收口。
- queued（目标引擎不可达）同样收口源节点。
- 派发失败 → 还原源节点。
- 并发同单 issue 节点派发仅一路落库；跨场景在途节点命中 Issue 级互斥并留痕；
  终态旧节点允许重派。

回归：#6227 同源派发（通过）；#1667 队列用例在基线 `aa651773` 上即为既有失败，非本改动引入。