# Issue #5207 任务拆解

- [x] 入口新增 `refresh_binding` 参数并逐层透传（route / _run_redispatch / _redispatch_event / internal）。
- [x] 新增 `_resolve_scene_skill_binding` / `_rebuild_refreshed_prompt` / `_refresh_task_binding`。
- [x] 新增 `_apply_refreshed_binding_to_row`，覆盖 queued 复用 / requeue / local_only 复用。
- [x] 终态重建使用刷新后的 task 快照；无关联任务回执附默认绑定信息。
- [x] 回执新增 binding_source / binding_degraded / effective_skill(_id) / engine_source / effective_engine。
- [x] 出口日志打印绑定来源、降级标记。
- [x] 文档：event-redispatch-design.md §8；a2a-redo-button-design.md §1 补充语义对比。
- [x] 新增 `tests/runtime/test_issue_5207_redispatch_refresh_binding.py` 覆盖两种取值与降级。
- [ ] 自审查（5 轴 + 开源前置增量检查）。
- [ ] 提交、推送、创建 PR、Issue 评论、A2A 通知 QA。