# Issue #6249 — 实现方案（plan）

## 现状

- `src/api/scene_skill_scope.py` 已提供单一判官 `evaluate`，覆盖 repo/user/official
  技能档位判定与改绑候选，但未产出「根因标记 + 修复路径」的聚合结构与统一文案。
- 保存/更新/应用路径经 `scenes._validate_scene_skill_scope` 已校验并 400；
  400 只含 violations/改绑候选，无根因标记与可执行修复路径。
- 派发前置门禁 `event_pipeline._enqueue_pipeline_task` 已调用 `evaluate` 并在失败时
  走 `_fail_skill_resolve_event`（`skill_resolve_failed`），但没有根因标记，
  无法从事件留痕区分「配置/作用域类失败」与「环境类失败」。

## 方案

1. `scene_skill_scope` 新增共享产出：
   - `failure_root_cause(result)`：归一为 `scope_mismatch` / `scope_lookup_error` /
     `skill_invalid` / `skill_unresolved` / `skill_scope_denied`。
   - `repair_paths(result)`：改绑候选 / 上传 repo 级 / 调整引用 / 调整场景 scope，
     去重保序且永不为空。
   - `evaluate_scene_consistency(nodes, repo_key, scene_scope, ...)`：逐节点复用
     `evaluate`，聚合 `root_cause`、`repair_paths`、`violations`。
2. `scenes._validate_scene_skill_scope` 改用上述共享函数；400 detail 顶层新增
   `root_cause` / `repair_paths`（violations[] 字段集保持不变，兼容前端契约）。
   新增 `GRAPE_SCENE_SCOPE_SAVE_ON_MISMATCH=warn|allow|degrade` 降级开关，默认硬拒绝。
3. `_fail_skill_resolve_event` 生成根因与修复路径，写入 result / 观测事件 payload /
   failure_info.failure_category；`_fail_event` 把 diag.root_cause 透传到
   `failure_info.failure_category`，便于事件中心按根因分流。
4. A2A 400 回执补充 `root_cause` / `repair_paths`，message 附首条修复路径。

## 影响面

- `src/api/scene_skill_scope.py`（新增共享函数）。
- `src/domains/mgmt/routes/scenes.py`（保存/更新校验接入 + 降级开关）。
- `src/domains/runtime/pipeline/event_pipeline.py`（派发留痕根因 + failure_category）。
- `src/domains/runtime/routes/webhook.py`（A2A 400 结构化修复路径）。

## 风险

- 校验误判（字段缺失）：沿用 `evaluate` 既有缺省处理（disabled/empty 放行、
  unresolved 走存量兼容）。
- 存量不匹配场景升级后被拒：提供告警降级开关；默认仍硬拒绝以从源头阻断。