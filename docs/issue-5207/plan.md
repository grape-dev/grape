# Issue #5207 实现方案

## 1. 入口参数

`routes/events.py`：

- `redispatch_event(seq, local_only=False, refresh_binding=False, user=...)`
  新增查询参数，默认 `false` 保持兼容。
- `_run_redispatch(..., refresh_binding=False)` 与
  `_redispatch_event(..., refresh_binding=False)` 逐层透传。
- `redispatch_event_internal(seq, user, refresh_binding=False)` 同步支持（默认 false）。

## 2. 绑定刷新

新增纯函数/粘合层（易测试，不依赖具体分支）：

- `_resolve_scene_skill_binding(repo_key, agent_type, issue_id, scene_id, scene_uid)`：
  读取 Issue 当前场景节点 skill 名与权威 `skill_id`
  （`resolve_skill_from_pipeline` + `resolve_scene_node_skill_id` +
  `resolve_skill_dispatch(allow_user=False)`）。
- `_rebuild_refreshed_prompt(...)`：按新 skill 重建 prompt，避免 prompt 内嵌旧技能名。
- `_refresh_task_binding(old, evt, refresh_binding)`：返回 `(updated_old, binding_info)`：
  - false → 原快照 + `binding_source=original_payload`；
  - true 且有绑定 → 副本替换 `skill`/`skill_id`/`skill_allow_user=0`/`prompt` +
    `binding_source=refreshed`；
  - true 但绑定缺失 → 原载荷 + `binding_degraded=true`（fail-open，不阻断重派）。
- `_apply_refreshed_binding_to_row(cursor, task_id, old, info)`：
  queued 复用 / dispatched-running requeue 复用原行时把刷新后的 skill/prompt 写回。
- engine 绑定沿用既有 `_redispatch_pool_columns`（场景现行配置优先）；刷新成功且场景
  权威时标 `engine_source=refreshed`。

## 3. 分支接线

- local_only queued 复用：复用行 UPDATE 同事务刷新 skill/prompt。
- dispatched/running requeue：requeue 同事务刷新原行 skill/prompt。
- queued 复用：复用行 UPDATE 同事务刷新。
- 终态/缺失重建：刷新后的快照进入 `_build_enqueue_kwargs`，新任务即新 skill。
- 无关联任务（onboarding/a2a/run_pipeline）：回执附带默认绑定信息。

## 4. 回执与日志

- `_redispatch_success` 调用点统一追加 `_redispatch_binding_extra(info, engine_id)`。
- 出口日志新增：
  `[redispatch] seq=<n> binding source=<...> skill=<...> engine=<...> engine_source=<...> degraded=<0|1>`。

## 5. 文档

- `docs/new-version1/event-redispatch-design.md` §8：refresh_binding 语义、回执字段、
  与 a2a redo 差异。
- `docs/weekly-06/a2a-redo-button-design.md` §1：补绑定来源对比与速记。

## 6. 测试

- `tests/runtime/test_issue_5207_redispatch_refresh_binding.py`：
  - 默认 false → 原 skill、`original_payload`、未降级；
  - true 且场景有绑定 → 新 skill/id、prompt 含新技能、`refreshed`；
  - true 但绑定缺失 → 原 skill、`original_payload` + `binding_degraded=true`；
  - 终态重建集成：enqueue kwargs 使用刷新后的 skill，回执带 `effective_skill`。
- 现有 redispatch / 池列 / queued 回归保持不变（基线既有 5 个失败与本改动无关）。