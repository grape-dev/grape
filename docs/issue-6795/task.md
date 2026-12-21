# Tasks: Issue #6795

1. [x] 代码线索考察：`evaluate()` except 分支 / `_node_scope_check` 未传 `on_error` / claim_metrics 指标口径 / alerts.yml / CONFIGURATION 运行时开关。
2. [ ] 红：新增 `tests/mgmt/test_issue_6795_scene_skill_scope_db_lock.py`（判官瞬时分类 / 派发入口降级与 deny 双分支 / valid_targets 不塌缩 / 计数器）。
3. [ ] 绿：`scene_skill_scope.py`（`is_transient_db_error` + `on_transient` + 计数）、`scene_targets.py`（`_node_scope_check` 传 `on_transient="allow"`）、`src/kernel/scene_skill_scope_metrics.py` + observability install。
4. [ ] 告警与手册：`deploy/alerts.yml` 新增规则；`docs/CONFIGURATION.zh.md`/`.md` 补 `GRAPE_SCENE_SCOPE_ON_ERROR`。
5. [ ] 回归：新测试 + `test_issue_1758_scene_skill_scope.py` + `test_issue_5187_scene_user_skill_owner.py` 全量。
6. [ ] 自审查（5 轴 + pre-pr 增量检查）→ Step 5b 在途 PR 扫描 → 建 PR（base=dev-liufei）→ Issue 评论 → A2A QA。
