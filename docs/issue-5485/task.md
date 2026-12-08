# Issue #5485 — 任务拆解

- [x] 修正 `src/api/org_context.py::validate_org_scene_entry` 判定口径，移除 `org_id` 推断。
- [x] 400 话术补充 `is_org_repo` / `scene_type` 当前值与可执行指引。
- [x] `backfill_org_id_by_repo`（runtime / mgmt）补约束注释，明确只写归属列。
- [x] 回归测试：团队 org_id 普通场景放行、组织仓库 + 普通场景按普通场景放行、回填后结果一致。
- [x] 运行 `tests/api/test_org_scene_zero_sentinel.py`、`tests/mgmt/test_org_scene_template.py`。
- [x] 运行相关 mgmt 回填/组织绑定测试。
